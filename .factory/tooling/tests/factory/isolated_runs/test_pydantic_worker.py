"""Real Local delivery, Pydantic SDK wire and model-independent stop tests."""

import asyncio
import json
import os
import shutil
from pathlib import Path
from typing import Any

import httpx2
import pytest
from pydantic_ai.workspaces import LocalWorkspaceBackend

from factory.environment import use_environment
from factory.isolated_runs import macos_worker as local
from factory.isolated_runs.binding import CONTROL, Binding
from factory.isolated_runs.pydantic_worker.agent import run_agent
from factory.isolated_runs.pydantic_worker.controller import receive_packet
from factory.isolated_runs.pydantic_worker.policy import MODEL, ROUTE, Assignment, Harness, Route
from factory.isolated_runs.pydantic_worker.provider import Meter, RequestStopped
from factory.runtime.implement_runtime import _attempt_address, worker_report_ingress
from factory.runtime.packets.content import packet_confirmed
from factory.runtime.scheduling.run_sessions import RunSessions
from factory.runtime.workflow_config import load_config, pool
from factory.runtime.workflow_core import Invalid, atomic_json, graph_identity
from tests.factory.runtime.workflow_fixture import WorkflowFixture

NODE = "write-label"
MARKER = "π one explicit rule"
PASS: dict[str, Any] = {
    "stage_result": "WRITES_READY",
    "summary": "Internal label updated.",
    "write_result": {
        "code": ["lib/example.dart"],
        "tests": ["behavior"],
        "docs_current": "Internal change.",
    },
}


def configure(data: dict[str, Any], harness: str) -> None:
    data["adapters"]["direct"] = {"runner": "pydantic", "harness": harness}
    data["models"]["direct"] = {
        "adapter": "direct",
        "id": ROUTE,
        "effort": "max",
    }
    group = data["agent_workers"]["implementer"]
    group["profiles"] = {"implementer": {"model": "direct"}}
    group["default_profile"] = "implementer"
    group["capabilities"]["web"] = False
    group["mcp"] = []


def completion(
    name: str,
    args: dict[str, Any],
    turn: int = 1,
    *,
    cost: float | None = 0.001,
    output_tokens: int = 9,
) -> httpx2.Response:
    return httpx2.Response(
        200,
        json={
            "id": f"gen-{turn}",
            "model": MODEL,
            "provider": "Fixture",
            "created": 100,
            "object": "chat.completion",
            "choices": [
                {
                    "index": 0,
                    "message": {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            {
                                "type": "function",
                                "id": f"call-{turn}",
                                "function": {"name": name, "arguments": json.dumps(args)},
                            }
                        ],
                    },
                    "finish_reason": "tool_calls",
                }
            ],
            "usage": {
                **({"cost": cost} if cost is not None else {}),
                "prompt_tokens": 91,
                "completion_tokens": output_tokens,
                "total_tokens": 91 + output_tokens,
                "prompt_tokens_details": {"cached_tokens": 11},
                "completion_tokens_details": {"reasoning_tokens": 3},
            },
        },
    )


@pytest.mark.level("integration")
@pytest.mark.parametrize("harness", ["coder", "freehand"])
def test_fresh_direct_delivery(
    request: pytest.FixtureRequest, tmp_path: Path, harness: Harness
) -> None:
    from dataclasses import asdict

    fixture = WorkflowFixture(request.addfinalizer)
    path = fixture.config_file(lambda data: configure(data, harness))
    fixture.config = load_config(path)
    assert pool(fixture.config, "implementer") == "native"
    (fixture.root / "AGENTS.md").write_text(MARKER, encoding="utf-8")
    fixture.init()
    assert NODE in fixture.ledger.next_actions()["assignment_tickets"]
    delivery = fixture.claim(NODE)["delivery"]
    assert (
        isinstance(delivery, dict)
        and delivery["action"] == "run_pydantic"
        and delivery["handle"] is None
    )
    state = fixture.ledger.read()
    dispatch = state["nodes"][NODE]["dispatch_id"]
    handle = RunSessions(state).acp_name("author")
    expected = local._prepare_packet(fixture.ledger, NODE, direct=True).decode()
    assert len(expected) == 64
    fixture.ledger.bind(NODE, handle, ROUTE, expected_dispatch=dispatch)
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
    from factory.isolated_runs.receiver_read import _role_routes

    [route] = _role_routes(fixture.root, fixture.ledger.read())
    assert route.requested_runner == "pydantic" and route.requested_provider == "openrouter"
    assert route.confirmed_model is None and route.confirmed_provider is None
    address = _attempt_address(fixture.ledger, NODE)
    channel = local._socket_path(state["run_id"], dispatch)
    control = tmp_path / "control"
    control.mkdir()
    binding = Binding(
        run_id=state["run_id"],
        workspace=str(fixture.root),
        config_path=state["config"]["_path"],
        task="Test direct delivery",
        mode="worktree",
    )
    atomic_json(control / "start.json", binding.model_dump(mode="json"))
    with (
        use_environment({CONTROL: str(control)}),
        worker_report_ingress(
            fixture.ledger,
            address,
            channel,
            worker_uid=os.getuid(),
            worker_gid=os.getgid(),
            local=True,
        ),
    ):

        def exchange(msg: dict[str, object]) -> object:
            return local._mcp_send(str(channel), msg, timeout=10)

        with pytest.raises(ValueError):
            receive_packet(asdict(address), "0" * 64, exchange, lambda: False)
        assert not packet_confirmed(fixture.ledger.read()["nodes"][NODE])
        packet = receive_packet(asdict(address), expected, exchange, lambda: False)
        assert packet.count(MARKER) == 1
        assert "native-packet.md" not in packet and "factory_dispatch" not in packet
        assert packet.count("return_report") == 1 and "docs_current" in packet
        assert "Judge may use shell" not in packet and "through your final reply" not in packet
        assert "workflow prepare-report" not in packet and "workflow handoff" not in packet
        assert "worker-rules.md" in packet and "verification-rules.md" in packet
        assert packet_confirmed(fixture.ledger.read()["nodes"][NODE])


@pytest.mark.level("integration")
@pytest.mark.parametrize("harness", ["coder", "freehand"])
@pytest.mark.parametrize("bad", ["missing", "whitespace", "scope"])
@pytest.mark.parametrize("first_cost", [-0.1, 45.0])
def test_actual_schemas_and_one_format_repair(
    bad: str,
    first_cost: float,
    tmp_path: Path,
    harness: Harness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "factory.isolated_runs.pydantic_worker.agent.TRANSCRIPT_PATH",
        str(tmp_path / "transcript.json"),
    )
    monkeypatch.setenv("PYDANTIC_AI_NO_VERSION_CHECK", "1")
    monkeypatch.setenv("PYDANTIC_AI_NO_BANNER", "1")
    (tmp_path / "AGENTS.md").write_text("MUST_NOT_LOAD", encoding="utf-8")
    skill = tmp_path / ".agents/skills/unrelated/SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text(
        "---\nname: unrelated\ndescription: MUST_NOT_LOAD\n---\nUNRELATED", encoding="utf-8"
    )
    calls: list[dict[str, Any]] = []
    invalid = {
        "missing": {"stage_result": "WRITES_READY"},
        "whitespace": {**PASS, "summary": "   "},
        "scope": {**PASS, "write_result": {**dict(PASS["write_result"]), "tests": ["wrong"]}},
    }[bad]

    def send(request: httpx2.Request) -> httpx2.Response:
        data = json.loads(request.content)
        calls.append(data)
        assert "MUST_NOT_LOAD" not in str(data)
        return completion(
            "return_report",
            invalid if len(calls) == 1 else PASS,
            len(calls),
            cost=first_cost if len(calls) == 1 else 0,
            output_tokens=8192,
        )

    assignment = Assignment(
        route=Route(id=ROUTE, effort="max"),
        harness=harness,
        source_hash="source",
        owned=["lib/example.dart"],
        tests=["behavior"],
    )
    meter = Meter(
        assignment, "session", lambda: False, httpx2.MockTransport(send), lambda rows: None
    )
    # Only scripted output calls use this local backend, never an untrusted model or shell.
    workspace = LocalWorkspaceBackend(str(tmp_path))
    result = asyncio.run(run_agent(MARKER, workspace, "fixture", meter))
    assert result.summary == PASS["summary"] and len(calls) == len(meter.rows) == 2
    assert str(calls[0]).count(MARKER) == 1
    form = next(
        t["function"]["parameters"]
        for t in calls[0]["tools"]
        if t["function"]["name"] == "return_report"
    )
    assert form["properties"]["summary"]["minLength"] == 1
    assert "pattern" not in form["properties"]["summary"]
    for call in calls:
        assert call["model"] == MODEL
        guidance = "\n".join(m["content"] for m in call["messages"] if m["role"] == "system")
        assert "in the foreground" in guidance
        assert "run commands in the background" not in guidance
        assert "reply without calling a tool" not in guidance
        assert "may keep running" not in guidance
        assert (str(tmp_path / "transcript.json") in guidance) == (harness == "freehand")
        assert not {"max_tokens", "max_completion_tokens", "max_output_tokens"}.intersection(call)
        assert call["reasoning"] == {"effort": "max"}
        assert call["provider"] == {"allow_fallbacks": False}
    expected = {"return_report", "shell"}
    if harness == "coder":
        expected.update({"read_file", "write_file", "edit_file", "list_files", "grep"})
    assert {tool["function"]["name"] for tool in calls[0]["tools"]} == expected
    assert "fixture" not in str(meter.rows) and MARKER not in str(meter.rows)
    first, second = (row.receipt for row in meter.rows)
    assert first.usage and first.usage.output_tokens == 8192
    if first_cost < 0:
        assert first.cost is None
    else:
        assert first.cost and first.cost.amount == first_cost
    assert second.cost and second.cost.amount == 0


def _scripted_helper(path: Path) -> int:
    from unittest.mock import patch

    from factory.isolated_runs.pydantic_worker import controller

    turn = 0

    async def send(request: httpx2.Request) -> httpx2.Response:
        nonlocal turn
        turn += 1
        if (path.parent / "pause-test").exists():
            (path.parent / f"sent-{turn}").touch()
            async with asyncio.timeout(25):
                while not (path.parent / "unpause-test").exists():
                    await asyncio.sleep(0.05)
        if turn == 1:
            assert request.headers["authorization"] == "Bearer fixture-controller-key"
            return completion(
                "shell",
                {
                    "command": 'test -z "$CODEX_HOME$OPENROUTER_API_KEY" && test "$(id -u)" != 0 && printf updated > lib/example.dart && printf done'
                },
                turn,
                cost=None,
            )
        if turn == 2:
            assert any(
                m["role"] == "tool" and "done" in str(m)
                for m in json.loads(request.content)["messages"]
            )
            return completion("return_report", PASS, turn)
        raise AssertionError("unexpected retry")

    real = controller.invoke

    async def controlled(*args: Any) -> int:
        return await real(*args, transport=httpx2.MockTransport(send))

    with patch.object(controller, "invoke", controlled):
        return local._helper_invoke(path)


def scripted_command(path: Path) -> list[str]:
    import sys

    return [
        sys.executable,
        "-I",
        "-c",
        f"import sys; sys.path.insert(0,{str(Path(local.__file__).resolve().parents[2])!r}); "
        "from pathlib import Path; from tests.factory.isolated_runs.test_pydantic_worker import _scripted_helper; "
        "sys.exit(_scripted_helper(Path(sys.argv[1])))",
        str(path),
    ]


def managed_fixture(
    request: pytest.FixtureRequest,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    harness: Harness,
    *,
    collision: bool = False,
) -> tuple[WorkflowFixture, Path, Binding]:
    import subprocess

    from factory.runtime.workflow_sources import lock_source

    fixture = WorkflowFixture(request.addfinalizer)

    def setup(data: dict[str, Any]) -> None:
        configure(data, harness)

    path = fixture.config_file(setup)
    fixture.config = load_config(path)
    fixture.enable_verifier()
    (fixture.root / ".gitignore").write_text(".factory/\nbundle/\n", encoding="utf-8")

    def git(*args: str) -> str:
        return subprocess.check_output(
            ["git", *args],
            cwd=fixture.root,
            text=True,
            env={
                "PATH": "/usr/bin:/bin",
                "GIT_CONFIG_GLOBAL": os.devnull,
                "GIT_CONFIG_NOSYSTEM": "1",
            },
        ).strip()

    if collision:
        reserved = fixture.root / ".pydantic-ai-harness"
        reserved.mkdir()
        (reserved / "README.md").write_text("project-owned")
    git("init", "--template=", "-b", "main")
    git("add", ".")
    git(
        "-c",
        "user.name=Fixture",
        "-c",
        "user.email=fixture@example.invalid",
        "commit",
        "-m",
        "base",
    )
    graph = {
        **fixture.g,
        "sources": {
            name: lock_source(fixture.root, source) for name, source in fixture.g["sources"].items()
        },
    }
    state = fixture.ledger.init(
        fixture.g, fixture.config, managed_intake_sha256=graph_identity(graph)
    )
    control = tmp_path / "control"
    control.mkdir(mode=0o700)
    binding = Binding(
        run_id=state["run_id"],
        workspace=str(fixture.root),
        config_path=fixture.config["_path"],
        task="Direct fixture",
        mode="worktree",
        base_sha=git("rev-parse", "HEAD"),
    )
    atomic_json(control / "start.json", binding.model_dump(mode="json"))
    drafts = tmp_path.resolve() / "drafts"
    drafts.mkdir(mode=0o700)
    monkeypatch.setattr(local, "_draft_path", lambda _target, _run, dispatch: drafts / dispatch)
    return fixture, control, binding


@pytest.mark.level("integration")
@pytest.mark.skipif(
    not shutil.which("codex") or os.geteuid() == 0, reason="Requires Local codex sandbox"
)
@pytest.mark.parametrize("harness", ["coder", "freehand"])
def test_managed_local_with_codex_sandbox(
    request: pytest.FixtureRequest,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    harness: Harness,
) -> None:

    from factory.runtime.observability.acpx_usage import native_usage

    fixture, control, binding = managed_fixture(request, tmp_path, monkeypatch, harness)
    monkeypatch.setenv("OPENROUTER_API_KEY", "fixture-controller-key")

    monkeypatch.setattr(local, "_helper_command", scripted_command)
    local.drive_attempt(fixture.ledger, control, binding, NODE)
    state = fixture.ledger.read()
    dispatch = state["nodes"][NODE]
    invocation = local._invocation_path(control, dispatch["dispatch_id"])
    assert dispatch["status"] == "done", (
        state["events"][-2].get("reason"),
        local._read_json(invocation / "result.json"),
        local._read_json(invocation / "helper-error.json"),
        (invocation / "helper.log").read_text()[-400:],
    )
    assert (fixture.root / "lib/example.dart").read_text() == "updated"
    assert (invocation / "released.json").exists()
    assert not (invocation / "snapshot/transcript.json").exists()
    assert not (invocation / "snapshot/.pydantic-ai-harness").exists()
    assert all(
        b"fixture-controller-key" not in f.read_bytes()
        for f in invocation.rglob("*")
        if f.is_file()
    )
    rows = native_usage(state["events"])
    assert len(rows) == 2 and all(row.direct and row.direct.status == "ok" for row in rows)
    from factory.database.sqlite.sqlite_export_feed import read_run
    from factory.runtime.observability.epic_usage import calculate, single_run
    from factory.runtime.observability.export_feed import RunObservation
    from factory.runtime.observability.otlp_projection import project

    [record] = [r for r in read_run(fixture.root, state["run_id"]) if isinstance(r, RunObservation)]
    spans = [s for s in project(record) if s.name == "factory.pydantic.request"]
    assert len(spans) == 2 and len({s.span_id for s in spans}) == 2
    charges = []
    for span in spans:
        attrs = {a.key: a.value for a in span.attributes}
        if "factory.cost.amount" in attrs:
            charges.append(attrs["factory.cost.amount"].double_value)
        else:
            assert not any(key.startswith("factory.cost.") for key in attrs)
        assert attrs["gen_ai.usage.input_tokens"].int_value == 91
        assert attrs["gen_ai.response.model"].string_value == MODEL
        assert b"fixture-controller-key" not in span.SerializeToString()
    assert charges == [0.001]
    from http.server import BaseHTTPRequestHandler, HTTPServer
    from threading import Thread

    from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (
        ExportTraceServiceRequest,
    )

    from factory.runtime.observability.otlp_bridge import Receiver

    payloads: list[bytes] = []

    class Sink(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            if (
                self.path == "/v1/traces"
                and self.headers["Content-Type"] == "application/x-protobuf"
            ):
                payloads.append(self.rfile.read(int(self.headers["Content-Length"])))
            self.send_response(200)
            self.send_header("Content-Type", "application/x-protobuf")
            self.send_header("Content-Length", "0")
            self.end_headers()

    with HTTPServer(("127.0.0.1", 0), Sink) as sink:
        thread = Thread(target=sink.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        try:
            receiver = Receiver(f"http://127.0.0.1:{sink.server_port}/v1/traces", {})
            assert receiver.send(tuple(spans)) == 0
        finally:
            sink.shutdown()
            thread.join(timeout=2)
    [encoded] = payloads
    assert b"fixture-controller-key" not in encoded and b"Internal label updated" not in encoded
    received = ExportTraceServiceRequest.FromString(encoded)
    assert list(received.resource_spans[0].scope_spans[0].spans) == spans
    totals = calculate(single_run(record))
    assert totals.model_responses == 2
    assert all(r.receipt.basis == "openrouter-v1" for r in rows)
    assert "verify-label" in fixture.ledger.next_actions()["verification_tickets"]
    assert fixture.verify()["outcome"] == "PASS"
    proof = local._read_json(invocation / "result.json")
    assert isinstance(proof, dict)
    assert local.read_result(invocation, proof["address"]) == proof
    assert local.read_result(invocation, {**proof["address"], "dispatch_id": "0" * 32}) is None
    (invocation / "workspace-stopped").unlink()
    assert local.read_result(invocation, proof["address"]) is None


@pytest.mark.level("integration")
@pytest.mark.parametrize(
    "stage", ["FAIL_CODE", "FAIL_TEST", "BLOCKED_TOOL_ERROR", "NEEDS_PLANNING"]
)
def test_unsuccessful_author_handoffs(request: pytest.FixtureRequest, stage: str) -> None:
    from factory.isolated_runs.pydantic_worker.agent import AuthorReport
    from factory.isolated_runs.pydantic_worker.controller import report_draft
    from factory.runtime.state_io import parse_report_draft

    fixture = WorkflowFixture(request.addfinalizer)
    fixture.config = load_config(fixture.config_file(lambda data: configure(data, "coder")))
    fixture.init()
    fixture.start(NODE)
    original = fixture.report(NODE)
    fields: dict[str, object] = {
        "stage_result": stage,
        "summary": "Unable to complete",
        "evidence": "Scoped evidence",
    }
    if stage.startswith("FAIL"):
        fields["unsuccessful_attempt"] = {
            "attempted_work": "Updated label",
            "unmet_requirement": "Missing label",
            "evidence": "Scoped evidence",
        }
    assignment = Assignment(
        route=Route(id=ROUTE, effort="max"),
        harness="coder",
        source_hash=original["source_hash"],
        owned=["lib/example.dart"],
        tests=["behavior"],
    )
    draft = parse_report_draft(
        report_draft(original, assignment, AuthorReport.model_validate(fields))
    )
    assert draft["outcome"] == ("FAIL" if stage.startswith("FAIL") else "BLOCKED")
    fixture.ledger.finish(NODE, fixture.ledger.prepare_report(NODE, draft, []))
    assert fixture.ledger.read()["nodes"][NODE]["status"] == "blocked"


@pytest.mark.level("integration")
@pytest.mark.parametrize(
    "case",
    ["web", "mcp", "model", "effort", "harness", "connection", "image", "wrong_role"],
)
def test_fail_closed_profiles(request: pytest.FixtureRequest, case: str) -> None:
    fixture = WorkflowFixture(request.addfinalizer)

    def mutate(data: dict[str, Any]) -> None:
        configure(data, "coder")
        if case == "web":
            data["agent_workers"]["implementer"]["capabilities"]["web"] = True
        elif case == "mcp":
            data["agent_workers"]["implementer"]["mcp"] = ["context7.query-docs"]
        elif case == "model":
            data["models"]["direct"]["id"] = ROUTE.replace("1214", "1017")
        elif case == "effort":
            data["models"]["direct"]["effort"] = "low"
        elif case == "harness":
            data["adapters"]["direct"]["harness"] = "opencode"
        elif case == "connection":
            data["adapters"]["direct"]["connection"] = "opencode"
        elif case == "image":
            data["pydantic"] = {"image": "untrusted:latest"}
        else:
            data["agent_workers"]["judge"]["model"] = "direct"

    with pytest.raises(Invalid):
        load_config(fixture.config_file(mutate))


def _openrouter_request(case: str = "") -> httpx2.Request:
    from factory.isolated_runs.pydantic_worker.provider import BASE_URL

    return httpx2.Request(
        "POST",
        BASE_URL + ("/other" if case == "wrong_target" else "/chat/completions"),
        json={
            "model": MODEL,
            "reasoning": {"effort": "max"},
            "provider": {"allow_fallbacks": False},
            **({"plugins": [{"id": "web"}]} if case == "plugin" else {}),
        },
    )


@pytest.mark.level("unit")
@pytest.mark.parametrize(
    "case",
    [
        "400",
        "422",
        "429",
        "503",
        "max_requests",
        "revoked",
        "preempt",
        "wrong_model",
        "wrong_target",
        "plugin",
        "inconsistent_cache",
    ],
)
def test_no_unapproved_second_http_send(case: str, monkeypatch: pytest.MonkeyPatch) -> None:
    assignment = Assignment(
        route=Route(id=ROUTE, effort="max"),
        harness="freehand",
        source_hash="source",
        owned=["lib/example.dart"],
        tests=["behavior"],
    )
    if case == "max_requests":
        monkeypatch.setattr(Assignment, "request_limit", property(lambda _: 1))
    sent = 0

    def send(request: httpx2.Request) -> httpx2.Response:
        nonlocal sent
        sent += 1
        if case.isdigit():
            return httpx2.Response(int(case), json={"error": "opaque"})
        data = completion("return_report", PASS).json()
        if case == "inconsistent_cache":
            data["usage"]["prompt_tokens_details"]["cached_tokens"] = 999
        if case == "wrong_model":
            data["model"] = "wrong"
        return httpx2.Response(200, json=data)

    preempted = False

    def after_record(_: object) -> None:
        nonlocal preempted
        preempted = case == "preempt"

    meter = Meter(
        assignment,
        "session",
        lambda: preempted or case == "revoked" and sent > 0,
        httpx2.MockTransport(send),
        after_record,
    )

    async def run() -> None:
        if case in (
            "wrong_model",
            "wrong_target",
            "preempt",
            "plugin",
            "inconsistent_cache",
        ):
            with pytest.raises(RequestStopped):
                await meter.handle_async_request(_openrouter_request(case))
        else:
            await meter.handle_async_request(_openrouter_request(case))
        with pytest.raises(RequestStopped):
            await meter.handle_async_request(_openrouter_request(case))
        await meter.aclose()

    asyncio.run(run())
    if case == "preempt":
        assert sent == 0 and len(meter.rows) == 1 and meter.rows[0].status == "unsent"
        return
    assert sent == len(meter.rows) == (0 if case in {"wrong_target", "plugin"} else 1)
    if case.isdigit():
        assert meter.rows[0].receipt.cost is None
    if case == "inconsistent_cache":
        from factory.runtime.observability.acpx_usage import native_usage
        from factory.runtime.observability.epic_usage import calculate, single_run
        from factory.runtime.observability.export_feed import (
            ProcessUsageObservation,
            RunObservation,
        )
        from factory.runtime.observability.otlp_projection import project
        from factory.runtime.observability.projection import token_usage

        rows = native_usage(
            [
                {
                    "at": 1.0,
                    "event": "transport_returned",
                    "node": NODE,
                    "dispatch_id": "d",
                    "pydantic_requests": [meter.rows[0].model_dump()],
                }
            ]
        )
        record = RunObservation(
            "run", "project", "active", None, [], [], {"d"}, [], [], [], [], {}, rows
        )
        view = calculate(single_run(record))
        assert view.model_responses is None and view.gaps
        totals = token_usage(view)
        observation = ProcessUsageObservation(
            "run", "worker", "project", "1970-01-01T00:00:13Z", rows
        )
        [span] = [s for s in project(observation) if s.name == "factory.pydantic.request"]
        fields = {a.key for a in span.attributes}
        assert span.status.code == 2
        assert totals.measured_receipts == 0
        assert "gen_ai.usage.input_tokens" not in fields
        assert "factory.cost.amount" in fields
        assert "gen_ai.usage.cache_read.input_tokens" not in fields


@pytest.mark.level("unit")
@pytest.mark.parametrize("sent", [True, False])
def test_usage_recovery_excludes_unsent_bytes_and_never_counts_rejection_as_a_response(
    sent: bool,
) -> None:
    from factory.runtime.contracts import LedgerEvent
    from factory.runtime.observability.acpx_usage import native_usage
    from factory.runtime.observability.epic_usage import calculate, single_run
    from factory.runtime.observability.export_feed import ProcessUsageObservation, RunObservation
    from factory.runtime.observability.otlp_projection import project
    from factory.runtime.observability.usage import DirectRequest, Measurement

    row = DirectRequest(
        harness="freehand",
        started=10.0,
        body_bytes=200,
        tools=2,
        receipt=Measurement(session="bound", request="bound.1", provider="openrouter"),
    )
    first: LedgerEvent = {
        "at": 11.0,
        "event": "unknown",
        "dispatch_id": "one",
        "node": NODE,
        "pydantic_requests": [row.model_dump()],
    }
    row.status = "rejected" if sent else "unsent"
    row.ended = 12.0
    row.http_status = 429 if sent else None
    last: LedgerEvent = {
        **first,
        "at": 12.0,
        "event": "transport_returned",
        "pydantic_requests": [row.model_dump()],
    }
    [measured] = native_usage([first, last, last])
    assert measured.direct == row and measured.receipt.cost is None
    observation = ProcessUsageObservation(
        "run", "worker", "project", "1970-01-01T00:00:13Z", [measured]
    )
    run = RunObservation(
        "run", "project", "active", observation.at, [], [], {"one"}, [], [], [], [], {}, [measured]
    )
    accounting = calculate(single_run(run))
    assert accounting.model_responses is None and accounting.token_total is None
    if not sent:
        assert not accounting.lines and not accounting.gaps
    for source in (observation, run):
        [span] = [s for s in project(source) if s.name == "factory.pydantic.request"]
        attrs = {a.key: a.value for a in span.attributes}
        assert attrs["factory.request.status"].string_value == row.status
        assert ("factory.request.bytes" in attrs) is sent
        assert ("http.response.status_code" in attrs) is sent
        assert span.status.code == 2
        assert attrs.keys().isdisjoint(
            {
                "factory.cost.amount",
                "gen_ai.response.model",
                "gen_ai.usage.input_tokens",
                "gen_ai.usage.output_tokens",
            }
        )
        assert span.end_time_unix_nano - span.start_time_unix_nano == 2_000_000_000


@pytest.mark.level("integration")
@pytest.mark.skipif(
    not shutil.which("codex") or os.geteuid() == 0, reason="Requires Local codex sandbox"
)
@pytest.mark.parametrize("case", ["stop_http", "stop_shell", "edited_400", "edited_422"])
def test_stop_or_edited_history_never_resends(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    case: str,
) -> None:
    import secrets

    from pydantic_ai.exceptions import ModelAPIError, UnexpectedModelBehavior

    from factory.isolated_runs.pydantic_worker.workspace import private_workspace

    monkeypatch.setenv("PYDANTIC_AI_NO_VERSION_CHECK", "1")
    monkeypatch.setenv("PYDANTIC_AI_NO_BANNER", "1")
    directory = tmp_path.resolve()
    draft = directory / "draft"
    draft.mkdir(mode=0o700)
    (draft / ".factory").mkdir()
    (draft / ".factory/hidden").write_text("host only", encoding="utf-8")
    operation = secrets.token_hex(32)
    assignment = Assignment(
        route=Route(id=ROUTE, effort="max"),
        harness="freehand",
        source_hash="source",
        owned=["lib/example.dart"],
        tests=["behavior"],
    )
    sent = 0
    stop = False

    def revoked() -> bool:
        return stop or (draft / "active").is_file()

    async def send(request: httpx2.Request) -> httpx2.Response:
        nonlocal sent, stop
        sent += 1
        if case == "stop_http":
            stop = True
            await asyncio.sleep(10)
            raise AssertionError("uncancelled request")
        if case == "stop_shell":
            return completion(
                "shell",
                {
                    "command": "test ! -r .factory/hidden || exit 1; (sleep 2; touch late) </dev/null >/dev/null 2>&1 & touch active; sleep 10"
                },
            )
        if sent == 1:
            return completion(
                "shell",
                {
                    "command": "sed -i.bak 's/BEFORE_EDIT/AFTER_EDIT/g' .pydantic-ai-harness/transcript.json"
                },
            )
        assert sent == 2
        assert "AFTER_EDIT" in request.content.decode()
        return httpx2.Response(int(case[-3:]), json={"error": {"message": "edited input refused"}})

    meter = Meter(assignment, "bound", revoked, httpx2.MockTransport(send), lambda _: None)

    async def run() -> None:
        with private_workspace(operation, directory, draft) as workspace:
            with pytest.raises((ModelAPIError, UnexpectedModelBehavior, RequestStopped)):
                await run_agent("BEFORE_EDIT", workspace, "fixture", meter)

    asyncio.run(run())
    assert (directory / "workspace-stopped").read_text(encoding="ascii") == operation
    assert (draft / ".factory/hidden").read_text() == "host only"
    if case == "stop_shell":
        import time

        # Let a leaked background child reach its scheduled write before asserting.
        time.sleep(2.1)
    assert not (draft / "late").exists() and not (draft / ".pydantic-ai-harness").exists()
    if case.startswith("edited"):
        assert sent == 2 and meter.rows[-1].status == "rejected"
    else:
        assert sent == 1 and revoked()
        if case == "stop_http":
            assert meter.rows[0].status == "unknown" and meter.rows[0].receipt.cost is None


@pytest.mark.level("integration")
def test_preflight_rejection_cannot_leave_an_unknown_dispatch(
    request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fixture, control, binding = managed_fixture(
        request, tmp_path, monkeypatch, "coder", collision=True
    )
    monkeypatch.setenv("OPENROUTER_API_KEY", "fixture-controller-key")
    local.drive_attempt(fixture.ledger, control, binding, NODE)
    state = fixture.ledger.read()
    dispatch = state["nodes"][NODE]
    invocation = local._invocation_path(control, dispatch["dispatch_id"])
    assert (invocation / "released.json").is_file()
    assert not (invocation / "workspace-stopped").exists()
    result = local._read_json(invocation / "result.json")
    assert isinstance(result, dict) and result["workspace"] == "uncreated"
    assert result["pydantic_requests"] == [] and result["status"] == "failed"
    assert dispatch["status"] == "blocked"
    assert (fixture.root / ".pydantic-ai-harness/README.md").read_text() == "project-owned"


@pytest.mark.level("integration")
@pytest.mark.skipif(
    not shutil.which("codex") or os.geteuid() == 0, reason="Requires Local codex sandbox"
)
def test_recovery_revokes_only_the_original_direct_invocation(
    request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import subprocess

    from factory.runtime.observability.acpx_usage import native_usage
    from tests.factory.isolated_runs.test_home_receiver import eventually

    fixture, control, binding = managed_fixture(request, tmp_path, monkeypatch, "freehand")
    monkeypatch.setenv("OPENROUTER_API_KEY", "fixture-controller-key")
    monkeypatch.setattr(local, "_helper_command", scripted_command)
    launched: list[subprocess.Popen[bytes]] = []
    spawn = local.spawn_helper

    def start(profile: local.MacProfile) -> subprocess.Popen[bytes]:
        (profile.invocation / "pause-test").touch()
        child = spawn(profile)
        launched.append(child)
        return child

    def interrupt(profile: local.MacProfile, child: subprocess.Popen[bytes]) -> None:
        eventually((profile.invocation / "sent-1").exists, bool)
        raise InterruptedError("Receiver lost")

    monkeypatch.setattr(local, "spawn_helper", start)
    monkeypatch.setattr(local, "_wait_for_result", interrupt)
    with pytest.raises(InterruptedError, match="Receiver lost"):
        local.drive_attempt(fixture.ledger, control, binding, NODE)
    state = fixture.ledger.read()
    invocation = local._invocation_path(control, state["nodes"][NODE]["dispatch_id"])
    with use_environment({CONTROL: str(control)}):
        try:
            local.recover_interrupted_attempts(fixture.ledger, control, binding)
            assert (invocation / "revoked.json").exists()
            assert not (invocation / "released.json").exists()
            assert fixture.ledger.read()["nodes"][NODE]["status"] == "unknown"
        finally:
            (invocation / "unpause-test").touch()
            [child] = launched
            child.wait(timeout=40)
        local.recover_interrupted_attempts(fixture.ledger, control, binding)
        local.recover_interrupted_attempts(fixture.ledger, control, binding)
    current = fixture.ledger.read()
    assert (invocation / "released.json").is_file()
    assert (invocation / "workspace-stopped").exists()
    assert not (invocation / "sent-2").exists()
    assert current["nodes"][NODE]["status"] == "blocked"
    assert (fixture.root / "lib/example.dart").read_text() == "before"
    [observed] = native_usage(current["events"])
    assert observed.direct and observed.direct.ended is not None


@pytest.mark.level("integration")
@pytest.mark.skipif(
    not shutil.which("codex") or os.geteuid() == 0, reason="Requires Local codex sandbox"
)
def test_stop_sees_charges_even_if_terminal_receipt_was_lost(
    request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from factory.isolated_runs import receiver_lifecycle
    from factory.isolated_runs.pydantic_worker.evidence import observed_requests
    from factory.runtime.observability.acpx_usage import native_usage

    fixture, control, binding = managed_fixture(request, tmp_path, monkeypatch, "coder")
    monkeypatch.setenv("OPENROUTER_API_KEY", "fixture-controller-key")
    monkeypatch.setattr(local, "_helper_command", scripted_command)
    wait = local._wait_for_result

    def interrupt(profile: local.MacProfile, child: Any) -> None:
        result = wait(profile, child)
        assert result and result["status"] == "completed"
        child.wait(timeout=5)
        (profile.invocation / "result.json").rename(profile.invocation / "pending-test")
        raise InterruptedError("Lost proof")

    monkeypatch.setattr(local, "_wait_for_result", interrupt)
    ledger = fixture.ledger
    with pytest.raises(InterruptedError, match="Lost proof"):
        local.drive_attempt(ledger, control, binding, NODE)
    state = ledger.read()
    invocation = local._invocation_path(control, state["nodes"][NODE]["dispatch_id"])
    atomic_json(control / "stop.json", {"reason": "test stop"})
    original = (invocation / "request.json").read_bytes()
    changed = json.loads(original)
    changed["pydantic"]["harness"] = "freehand"
    atomic_json(invocation / "request.json", changed)
    with use_environment({CONTROL: str(control)}):
        state = receiver_lifecycle._stop_pilot_workers(control, binding, ledger, state, "test stop")
        assert state["nodes"][NODE]["status"] == "unknown"
        assert not (invocation / "released.json").exists()
        assert not native_usage(state["events"])
        assert "direct usage evidence is invalid" in state["events"][-1]["reason"]
        (invocation / "request.json").write_bytes(original)
        state = receiver_lifecycle._stop_pilot_workers(control, binding, ledger, state, "test stop")
        assert state["nodes"][NODE]["status"] == "unknown"
        assert not (invocation / "released.json").exists()
        measured = native_usage(state["events"])
        assert len(measured) == 2
        assert [row.receipt.cost.amount if row.receipt.cost else None for row in measured] == [
            None,
            0.001,
        ]
        (invocation / "pending-test").rename(invocation / "result.json")
        local.recover_interrupted_attempts(ledger, control, binding)
    assert (invocation / "released.json").exists()
    assert (fixture.root / "lib/example.dart").read_text() == "before"
    assert native_usage(ledger.read()["events"]) == measured
    result = local._read_json(invocation / "result.json")
    assert isinstance(result, dict)
    (invocation / "requests.json").write_bytes(b"bad")
    with pytest.raises(ValueError):
        observed_requests(
            invocation, result["address"], Assignment.model_validate(changed["pydantic"])
        )
    assert local.read_result(invocation, result["address"]) is None


@pytest.mark.level("integration")
def test_sdk_writer_and_native_worker_compete_for_the_same_slot(
    request: pytest.FixtureRequest,
) -> None:
    from factory.database.sqlite.workflow_db import database, pool_usage, request_worker_slot

    fixture = WorkflowFixture(request.addfinalizer)

    def tune(data: dict[str, Any]) -> None:
        configure(data, "coder")
        data["native"]["max_parallel_agents"] = 1
        data["execution"]["max_parallel_runs"] = 4

    fixture.config = load_config(fixture.config_file(tune))
    state = fixture.init()
    assert "pydantic" not in fixture.config["_limits"]
    assert fixture.config["_limits"]["native"] == 1
    assert fixture.config["execution"]["max_parallel_runs"] == 4
    assert pool(fixture.config, "judge") == pool(fixture.config, "implementer") == "native"
    fixture.claim(NODE)
    with database(fixture.root) as db:
        assert pool_usage(db, "native") == 1
        assert not request_worker_slot(db, state["run_id"], "b" * 32, "native", "shared", 1)


@pytest.mark.level("integration")
def test_account_limits_are_isolated_and_frozen(tmp_path: Path) -> None:
    import yaml

    from factory.runtime.workflow_config import verify_runtime_file
    from factory.runtime.workflow_core import digest
    from tests.factory.project.test_local_config import installation_at, project_at

    install = installation_at(tmp_path / "install")
    project = tmp_path / "project"
    project_at(project)
    path = install.method / "factory.yaml"
    data = yaml.safe_load(path.read_text())
    configure(data, "coder")
    data["models"]["plan"] = {
        "id": "openai-codex/gpt-6.2-sol",
        "effort": "medium",
        "adapter": "direct",
        "limits": {"max_plan_tokens": 120000},
    }

    path.write_text(yaml.safe_dump(data))
    config = load_config(path, installation=install, workspace_root=project)
    assert config["models"]["plan"]["limits"] == {"max_plan_tokens": 120000}
    assert "limits" not in config["models"]["direct"]
    before = digest(path.read_bytes())
    data = yaml.safe_load(path.read_text())
    data["models"]["plan"]["effort"] = "low"
    path.write_text(yaml.safe_dump(data))
    verify_runtime_file(config, str(path), before)
    data["models"]["plan"]["limits"]["max_plan_tokens"] = 80000
    path.write_text(yaml.safe_dump(data))
    with pytest.raises(Invalid, match="drift"):
        verify_runtime_file(config, str(path), before)


@pytest.mark.level("unit")
def test_queued_route_is_structural_and_physical_launch_checks_each_account_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from factory.isolated_runs.pydantic_worker import policy, workspace

    checked: list[str] = []
    monkeypatch.setattr(workspace, "check_workspace", lambda path: checked.append("tools"))
    monkeypatch.setattr(policy, "check_login", lambda provider, path: checked.append(provider))
    profile = dict(
        role="roles/implementer.md",
        runner="pydantic",
        harness="coder",
        enforcement="instructions",
        capabilities=dict(read=True, edit=True, commands=True, web=False),
    )
    models = {
        "a": dict(id=ROUTE, effort="max"),
        "b": dict(id="openai-codex/gpt-6.2-sol", effort="low"),
    }
    profiles = {
        "first": dict(profile, model="a"),
        "second": dict(profile, model="a"),
        "third": dict(profile, model="b"),
    }
    graph = {"agents": {name: {"profile": name} for name in profiles}}
    config = {"profiles": profiles, "models": models}
    for _ in range(2):
        assert local.validate_native_local_routes(graph, config) is None
    assert not checked
    local.validate_native_local_routes(graph, config, probe_direct=True)
    assert checked == ["tools", "openai-codex", "openrouter"]


@pytest.mark.level("unit")
def test_sandbox_timeout_blocks_qualification(monkeypatch: pytest.MonkeyPatch) -> None:
    import subprocess

    from factory.isolated_runs.pydantic_worker.workspace import check_workspace

    def timeout(*args: Any, **kwargs: Any) -> None:
        raise subprocess.TimeoutExpired("codex", 15)

    monkeypatch.setattr(shutil, "which", lambda *args, **kwargs: "/usr/bin/codex")
    monkeypatch.setattr(os, "geteuid", lambda: 501)
    monkeypatch.setattr(subprocess, "run", timeout)
    with pytest.raises(ValueError, match="preflight timed out"):
        check_workspace()


@pytest.mark.level("integration")
@pytest.mark.skipif(
    not shutil.which("codex") or os.geteuid() == 0, reason="Requires Local codex sandbox"
)
def test_local_tools_hide_host_and_stop_background_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pydantic_ai.workspaces import Workspace, WorkspaceTimeoutError

    from factory.isolated_runs.pydantic_worker.workspace import private_workspace

    base = tmp_path.resolve()
    draft = base / "private draft"
    (draft / ".factory").mkdir(parents=True)
    (draft / ".factory/blocked").write_text("project control")
    outside = base / "outside"
    outside.write_text("host-only")
    monkeypatch.setenv("OPENROUTER_API_KEY", "fixture-controller-only")
    monkeypatch.setenv("DOCKER_HOST", "unix:///should-not-need-docker")

    async def exercise() -> None:
        with private_workspace("e" * 64, base, draft) as tools:
            workspace = Workspace(tools)
            await workspace.write_text("file.txt", "inside")
            assert await workspace.read_text("file.txt") == "inside"
            result = await tools.run(
                'test -z "$OPENROUTER_API_KEY$DOCKER_HOST$CODEX_HOME" || exit 1; '
                "if cat .factory/blocked || cat ../outside || echo bad > ../outside; then exit 1; fi; "
                "(sleep 1; touch late) </dev/null >/dev/null 2>&1 & printf ok",
                shell=True,
                timeout=5,
            )
            assert result.exit_code == 0 and result.stdout == "ok"
            with pytest.raises(WorkspaceTimeoutError):
                await tools.run("sleep 1; touch after_timeout", shell=True, timeout=0.2)
        await asyncio.sleep(1.15)

    asyncio.run(exercise())
    assert outside.read_text() == "host-only"
    assert not (draft / "late").exists() and not (draft / "after_timeout").exists()
    assert (base / "workspace-stopped").read_text() == "e" * 64


@pytest.mark.level("integration")
@pytest.mark.skipif(
    not shutil.which("codex") or os.geteuid() == 0, reason="Requires Local codex sandbox"
)
def test_missing_command_cessation_never_seals_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from factory.isolated_runs.pydantic_worker.workspace import private_workspace

    def unconfirmed(child: object) -> None:
        raise OSError("fixture refused signal")

    monkeypatch.setattr(local, "_stop_owned_group", unconfirmed)
    draft = tmp_path.resolve() / "draft"
    draft.mkdir()
    with pytest.raises(RuntimeError, match="cessation is unproved"):
        with private_workspace("c" * 64, tmp_path, draft) as workspace:
            with pytest.raises(OSError, match="fixture refused"):
                asyncio.run(workspace.run(["/usr/bin/true"]))
    assert not (tmp_path / "workspace-stopped").exists()
