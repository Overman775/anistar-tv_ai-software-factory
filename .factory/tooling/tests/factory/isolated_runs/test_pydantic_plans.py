"""Run the SDK routes offline. Never consult a developer's account or contact a real model."""

import asyncio
import json
import shutil
import subprocess
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx2
import pytest
from pydantic_ai.messages import ModelResponse, ToolCallPart
from pydantic_ai.models.claude_agent import ClaudeAgentModel
from pydantic_ai.usage import RequestUsage
from pydantic_ai.workspaces import LocalWorkspaceBackend

from factory.isolated_runs.pydantic_worker import agent, policy
from factory.isolated_runs.pydantic_worker.evidence import observed_requests
from factory.isolated_runs.pydantic_worker.policy import Assignment, Harness, Route
from factory.isolated_runs.pydantic_worker.provider import Meter, RequestStopped
from factory.runtime.observability.usage import DirectRequest, counters
from factory.runtime.workflow_config import load_config
from factory.runtime.workflow_core import Invalid
from tests.factory.isolated_runs.test_pydantic_worker import PASS, configure
from tests.factory.runtime.workflow_fixture import WorkflowFixture

CODEX = Route(id="openai-codex/gpt-6.2-sol", effort="low")
CLAUDE = Route(id="claude-agent/claude-sonnet-5-5", effort="medium")


def _check_plan_export(row: DirectRequest, route: Route, incoming: int) -> None:
    from factory.runtime.contracts import LedgerEvent
    from factory.runtime.observability.acpx_usage import native_usage
    from factory.runtime.observability.export_feed import ProcessUsageObservation
    from factory.runtime.observability.otlp_projection import project

    event: LedgerEvent = {
        "at": 11.0,
        "event": "transport_returned",
        "dispatch_id": "d",
        "node": "work",
        "pydantic_requests": [row.model_dump(exclude_none=True)],
    }
    usage = ProcessUsageObservation(
        "run", "worker", "project", "1970-01-01T00:00:13Z", native_usage([event, event])
    )
    [span] = [s for s in project(usage) if s.name == "factory.pydantic.request"]
    attrs = {a.key: a.value for a in span.attributes}
    assert attrs["gen_ai.provider.name"].string_value == route.provider
    assert attrs["gen_ai.response.model"].string_value == route.model
    assert attrs["factory.usage.scope"].string_value == row.receipt.scope
    assert attrs["gen_ai.usage.input_tokens"].int_value == incoming
    assert not any(k.startswith("factory.cost.") for k in attrs)
    assert ("http.response.status_code" in attrs) == (route == CODEX)
    assert ("factory.request.bytes" in attrs) == (route == CODEX)


def assignment(route: Route, harness: Harness = "coder") -> Assignment:
    return Assignment(
        route=route.model_copy(deep=True),
        harness=harness,
        source_hash="fixture",
        owned=["lib/example.dart"],
        tests=["behavior"],
    )


FAKE_LOGIN = json.dumps(
    {
        "tokens": {
            "access_token": "fixture-only",
            "refresh_token": "fixture-no-refresh",
            "account_id": "fixture",
        }
    }
)


@pytest.fixture
def login(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Only an inert local credential shape is visible to the real Codex provider."""
    home = tmp_path / "client"
    home.mkdir()
    file = home / "auth.json"
    file.write_text(FAKE_LOGIN)
    monkeypatch.setenv("CODEX_HOME", str(home))
    monkeypatch.setenv("OPENROUTER_API_KEY", "unrelated-fixture")
    monkeypatch.setenv("OPENAI_API_KEY", "unrelated-fixture")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://unrelated.invalid")
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "unrelated-fixture")
    return file


def codex_response(name: str, args: dict[str, Any], *, model: str = CODEX.model) -> httpx2.Response:
    """One streamed Responses API tool call. No real login, redirects or sockets."""
    item = {
        "id": "fc_1",
        "type": "function_call",
        "name": name,
        "call_id": "call_1",
        "arguments": json.dumps(args),
        "status": "completed",
    }
    response = {
        "id": "resp_1",
        "object": "response",
        "model": model,
        "created_at": 1,
        "output": [],
        "status": "in_progress",
    }
    usage = {
        "input_tokens": 87,
        "output_tokens": 13,
        "total_tokens": 100,
        "input_tokens_details": {"cached_tokens": 40},
        "output_tokens_details": {"reasoning_tokens": 2},
    }
    events: list[dict[str, Any]] = [
        {"type": "response.created", "response": response},
        {
            "type": "response.output_item.added",
            "output_index": 0,
            "item": {**item, "arguments": "", "status": "in_progress"},
        },
        {
            "type": "response.function_call_arguments.delta",
            "output_index": 0,
            "item_id": "fc_1",
            "delta": item["arguments"],
        },
        {
            "type": "response.function_call_arguments.done",
            "output_index": 0,
            "item_id": "fc_1",
            "arguments": item["arguments"],
            "name": name,
        },
        {"type": "response.output_item.done", "output_index": 0, "item": item},
        {
            "type": "response.completed",
            "response": {**response, "status": "completed", "output": [item], "usage": usage},
        },
    ]
    body = "".join(
        f"event: {e['type']}\ndata: {json.dumps(dict(e, sequence_number=i))}\n\n"
        for i, e in enumerate(events)
    )
    return httpx2.Response(200, headers={"content-type": "text/event-stream"}, text=body)


@pytest.mark.level("integration")
@pytest.mark.parametrize("route", [CODEX, CLAUDE])
@pytest.mark.parametrize("harness", ["coder", "freehand"])
def test_plan_config_omits_router_key_and_prices(
    request: pytest.FixtureRequest,
    route: Route,
    harness: Harness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fixture = WorkflowFixture(request.addfinalizer)
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)

    def select(data: dict[str, Any]) -> None:
        configure(data, harness)
        data["models"]["direct"] = {"adapter": "direct", **route.model_dump(exclude_unset=True)}

    config = load_config(fixture.config_file(select))
    profile = config["profiles"]["implementer"]
    assert policy.validate_profile(profile, config["models"][profile["model"]]) == route
    assert profile["harness"] == harness
    assert "pydantic" not in config and "limits" not in config["models"]["direct"]


@pytest.mark.level("unit")
@pytest.mark.parametrize(
    "model",
    [
        "openai/gpt-6",
        "openai-codex/deepseek",
        "anthropic/claude-sonnet-5-5",
        "claude-agent/sonnet",
        "claude-agent/deepseek/deepseek-v4.1-flash-1214",
        "claude-agent/claude-sonnet-5-5@x",
        "openai-codex/https://example.invalid",
        "openai-codex/gpt-6#effort=high",
    ],
)
def test_rejects_unbound_model_account_and_alias(model: str) -> None:
    with pytest.raises(ValueError):
        Route(id=model, effort="low")


@pytest.mark.level("integration")
@pytest.mark.parametrize(
    "case",
    ["price-on-plan", "tokens-on-api", "legacy-cost", "unsupported-effort", "legacy-output"],
)
def test_rejects_unsupported_model_settings(request: pytest.FixtureRequest, case: str) -> None:
    fixture = WorkflowFixture(request.addfinalizer)

    def select(data: dict[str, Any]) -> None:
        configure(data, "freehand")
        model = data["models"]["direct"]
        if case in ("price-on-plan", "unsupported-effort"):
            model.update(CODEX.model_dump(exclude_unset=True))
        if case == "unsupported-effort":
            model["effort"] = "max"
        elif case == "tokens-on-api":
            model["limits"] = {"max_plan_tokens": 300}
        elif case == "legacy-output":
            model["limits"] = {"max_output_tokens": 4096}
        else:
            model["limits"] = {"max_cost_usd": 1.0}

    with pytest.raises(Invalid):
        load_config(fixture.config_file(select))


@pytest.mark.level("unit")
@pytest.mark.parametrize(
    "method", ["claude.ai", "oauth_token", "api_key", "missing-plan", "not-json", "third-party"]
)
def test_claude_login_uses_only_first_party_plan(login: Path, method: str) -> None:
    def status(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        assert cmd[1:] == ["--setting-sources", "", "auth", "status", "--json"]
        assert (
            "ANTHROPIC_BASE_URL" not in kwargs["env"]
            and "ANTHROPIC_AUTH_TOKEN" not in kwargs["env"]
        )
        assert "OPENROUTER_API_KEY" not in kwargs["env"] and not list(Path(kwargs["cwd"]).iterdir())
        data = {
            "loggedIn": True,
            "authMethod": "claude.ai" if method in {"missing-plan", "third-party"} else method,
            "apiProvider": "firstParty" if method != "third-party" else "bedrock",
            "subscriptionType": None if method == "missing-plan" else "max",
        }
        return subprocess.CompletedProcess(
            cmd, 0, b"opaque" if method == "not-json" else json.dumps(data).encode(), b""
        )

    with patch.object(subprocess, "run", status):
        if method == "claude.ai":
            policy.check_login("claude-agent")
        else:
            with pytest.raises(ValueError, match="Claude"):
                policy.check_login("claude-agent")


@pytest.mark.level("unit")
def test_codex_login_refuses_unavailable_or_api_key_only(login: Path) -> None:
    with patch.object(
        subprocess,
        "run",
        return_value=subprocess.CompletedProcess([], 0, b"", b"Logged in using ChatGPT"),
    ) as cmd:
        policy.check_login("openai-codex")
        assert "OPENAI_API_KEY" not in cmd.call_args.kwargs["env"]
        assert cmd.call_args.kwargs["env"]["CODEX_HOME"] == str(login.parent)
        cmd.return_value = subprocess.CompletedProcess([], 0, b"", b"Logged in using an API key")
        with pytest.raises(ValueError, match="ChatGPT"):
            policy.check_login("openai-codex")
        login.unlink()
        with pytest.raises(ValueError, match="file login"):
            policy.check_login("openai-codex")


@pytest.mark.level("integration")
@pytest.mark.parametrize("harness", ["coder", "freehand"])
def test_codex_observes_one_stream_and_no_plan_dollar_receipt(
    harness: Harness,
    tmp_path: Path,
    login: Path,
) -> None:
    a = assignment(CODEX, harness)
    phases: list[str] = []

    def send(request: httpx2.Request) -> httpx2.Response:
        assert phases and phases[-1] == "unknown"
        assert request.headers["authorization"] == "Bearer fixture-only"
        assert str(request.url) == "https://chatgpt.com/backend-api/codex/responses"
        data = json.loads(request.content)
        assert data["model"] == CODEX.model and data["reasoning"]["effort"] == CODEX.effort
        assert data["store"] is False and data["stream"] is True
        return codex_response("return_report", PASS)

    before = login.read_bytes()
    meter = Meter(
        a,
        "s1",
        lambda: False,
        httpx2.MockTransport(send),
        lambda rows: phases.append(rows[-1].status),
    )
    result = asyncio.run(agent.run_agent("Fixture", LocalWorkspaceBackend(tmp_path), "", meter))
    assert result.outcome == "PASS" and phases[-1] == "ok" and login.read_bytes() == before
    [row] = meter.rows
    assert row.tools == (2 if harness == "freehand" else 7)
    assert row.body_bytes and row.http_status == 200
    assert row.receipt.provider == CODEX.provider and row.receipt.model == CODEX.model
    _check_plan_export(row, CODEX, 87)
    assert row.receipt.cost is None and row.receipt.basis == "codex"
    assert row.receipt.usage and row.receipt.usage.total_tokens == 100
    assert row.receipt.usage.cache_read_input_tokens == 40 and row.receipt.usage.thought_tokens == 2
    assert "fixture-only" not in row.model_dump_json() and "Fixture" not in row.model_dump_json()


@pytest.mark.level("integration")
@pytest.mark.parametrize("harness", ["coder", "freehand"])
def test_claude_maps_inclusive_cache_once_and_deletes_private_directory(
    harness: Harness,
    tmp_path: Path,
    login: Path,
) -> None:
    a = assignment(CLAUDE, harness)
    dirs = []
    from factory.isolated_runs.pydantic_worker.subscriptions import claude_model as original

    def factory(route: Route, directory: Path) -> Any:
        assert directory != tmp_path and not list(directory.iterdir())
        dirs.append(directory)
        return original(route, directory)

    async def result(model: ClaudeAgentModel, *args: Any, **kwargs: Any) -> ModelResponse:
        assert model.settings and model.settings.get("claude_agent_inherit_mcp_servers") is False
        assert model.settings.get("claude_agent_keep_transcripts") is False
        assert (
            model.settings.get("anthropic_effort") == "medium"
            and model.settings.get("max_retries") == 0
        )
        return ModelResponse(
            parts=[ToolCallPart("return_report", PASS, "call")],
            model_name=CLAUDE.model,
            usage=RequestUsage(
                input_tokens=26, output_tokens=11, cache_read_tokens=9, cache_write_tokens=3
            ),
        )

    def forbidden(request: httpx2.Request) -> httpx2.Response:
        raise AssertionError("Claude does not use a direct API, proxy or router key")

    meter = Meter(a, "c", lambda: False, httpx2.MockTransport(forbidden), lambda rows: None)
    with (
        patch.object(agent, "claude_model", factory),
        patch.object(ClaudeAgentModel, "request", result),
    ):
        report = asyncio.run(agent.run_agent("Fixture", LocalWorkspaceBackend(tmp_path), "", meter))
    assert report.outcome == "PASS" and dirs and not dirs[0].exists()
    [row] = meter.rows
    assert row.status == "ok" and row.body_bytes is None and row.http_status is None
    assert row.receipt.scope == "turn" and row.receipt.cost is None and row.receipt.usage
    _check_plan_export(row, CLAUDE, 26)
    values = counters(row.receipt.usage, row.receipt.basis)
    assert (
        values["input_tokens"] == 26
        and values["uncached_input_tokens"] == 14
        and values["total_tokens"] == 37
    )


@pytest.mark.level("integration")
@pytest.mark.parametrize(
    "failure",
    ["401", "403", "429", "500", "connection", "model", "over", "equal", "stopped", "router-key"],
)
def test_no_second_send_refresh_or_account_switch(
    tmp_path: Path,
    login: Path,
    failure: str,
) -> None:
    calls = []
    before = login.read_bytes()
    a = assignment(CODEX)
    if failure in ("over", "equal"):
        a.route.limits["max_plan_tokens"] = 99 if failure == "over" else 100

    def send(req: httpx2.Request) -> httpx2.Response:
        calls.append(str(req.url))
        if failure.isdigit():
            return httpx2.Response(int(failure), json={"error": {"message": "private fixture"}})
        if failure == "connection":
            raise httpx2.ConnectError("private fixture", request=req)
        if failure == "model":
            return codex_response("return_report", PASS, model="gpt-6-luna")
        return codex_response("shell", {"command": "printf next"})

    stopped = False

    def record(rows: list[DirectRequest]) -> None:
        nonlocal stopped
        if failure == "stopped":
            stopped = True

    meter = Meter(a, "n", lambda: stopped, httpx2.MockTransport(send), record)
    key = "unrelated" if failure == "router-key" else ""
    from pydantic_ai.exceptions import ModelAPIError

    with pytest.raises((RequestStopped, ModelAPIError)):
        asyncio.run(agent.run_agent("Fixture", LocalWorkspaceBackend(tmp_path), key, meter))
    assert login.read_bytes() == before
    assert calls == (
        []
        if failure in ("stopped", "router-key")
        else ["https://chatgpt.com/backend-api/codex/responses"]
    )
    if failure == "router-key":
        assert meter.rows == []
        return
    [row] = meter.rows
    assert "private fixture" not in row.model_dump_json() and row.receipt.cost is None
    assert row.ended
    if failure in ("over", "equal"):
        assert row.status == "ok" and row.receipt.usage and row.receipt.usage.total_tokens == 100
    elif failure == "stopped":
        assert row.status == "unsent"
    elif failure.isdigit():
        assert row.status == "rejected" and row.http_status == int(failure)
    elif failure == "model":
        assert row.status == "invalid" and row.receipt.model is None
    else:
        assert row.status == "unknown"


@pytest.mark.level("unit")
@pytest.mark.parametrize("route", [CODEX, CLAUDE])
def test_receipts_require_same_plan_and_scope(route: Route, tmp_path: Path) -> None:
    from factory.runtime.observability.usage import Measurement, Usage

    a = assignment(route)
    a.route.limits["max_plan_tokens"] = 500
    address: dict[str, object] = {"handle": "bound"}
    from factory.isolated_runs import macos_worker as local

    claude = route == CLAUDE
    row = DirectRequest(
        harness="coder",
        started=100,
        ended=101,
        status="ok",
        tools=7,
        body_bytes=None if claude else 512,
        http_status=None if claude else 200,
        receipt=Measurement(
            session="bound",
            request="bound.1",
            provider=route.provider,
            model=route.model,
            scope="turn" if claude else "request",
            basis="claude" if claude else "codex",
            usage=Usage(input_tokens=90, output_tokens=10, total_tokens=100),
        ),
    )

    def observe(value: dict[str, Any]) -> list[dict[str, object]]:
        local._atomic_json(tmp_path / "requests.json", {"address": address, "requests": [value]})
        return observed_requests(tmp_path, address, a, terminal=True, completed=True)

    assert len(observe(row.model_dump())) == 1
    for change in [
        {"cost": {"currency": "USD", "amount": 0.0}},
        {"model": "different"},
        {"provider": "openrouter"},
        {"scope": "request" if claude else "turn"},
        {"basis": "openrouter-v1"},
        {"usage": {"input_tokens": 550, "output_tokens": 1, "total_tokens": 551}},
        {"usage": {"input_tokens": 5, "output_tokens": 1, "total_tokens": 17}},
        {"previous_usage": {"input_tokens": 100}},
        {"tokens": 10},
    ]:
        batch = row.model_dump()
        batch["receipt"].update(change)
        with pytest.raises(ValueError):
            observe(batch)
    if claude:
        with pytest.raises(ValueError):
            observe({**row.model_dump(), "http_status": 200})


@pytest.mark.level("unit")
def test_selected_native_cli_versions_only() -> None:
    import sys

    from factory.isolated_runs import macos_worker as local

    with (
        patch.object(shutil, "which", return_value="/usr/bin/codex"),
        patch.object(subprocess, "run") as cli,
    ):
        versions = ["0.179.0", "0.180.0", "0.180.1", "0.179.0-dev"]
        for v in versions:
            cli.return_value = subprocess.CompletedProcess([], 0, "codex-cli " + v + "\n", "")
            if v == "0.179.0" or v == "0.180.0" and sys.platform == "darwin":
                assert local.codex_executable()
            else:
                with pytest.raises(ValueError, match="qualified version"):
                    local.codex_executable()
