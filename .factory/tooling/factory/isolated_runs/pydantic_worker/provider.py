"""HTTP admission for OpenRouter and Codex. Subscription receipts use normalized SDK usage."""

import hashlib
import json
import re
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

import httpx2
from openai import AsyncOpenAI
from pydantic_ai.models.openrouter import OpenRouterModel, OpenRouterModelSettings
from pydantic_ai.providers.openrouter import OpenRouterProvider

from factory.isolated_runs.pydantic_worker.policy import (
    EFFORT,
    MODEL,
    Assignment,
)
from factory.runtime.observability.usage import Charge, DirectRequest, Measurement, Usage

BASE_URL = "https://openrouter.ai/api/v1"


class RequestStopped(ValueError):
    """No more provider calls are authorized for this assignment."""


def _observed(row: DirectRequest, data: dict[str, Any]) -> None:
    usage = data["usage"]
    # Token evidence and charge can fail independently. Retain only verified fields.
    if usage.get("cost") is not None:
        try:
            row.receipt.cost = Charge(currency="USD", amount=usage["cost"])
        except ValueError:
            row.receipt.cost = None
    counters = Usage(
        input_tokens=usage["prompt_tokens"],
        output_tokens=usage["completion_tokens"],
        total_tokens=usage["total_tokens"],
        cache_read_input_tokens=(usage.get("prompt_tokens_details") or {}).get("cached_tokens"),
        thought_tokens=(usage.get("completion_tokens_details") or {}).get("reasoning_tokens"),
    )
    if (
        (counters.cache_read_input_tokens or 0) > usage["prompt_tokens"]
        or (counters.thought_tokens or 0) > usage["completion_tokens"]
        or usage["prompt_tokens"] + usage["completion_tokens"] != usage["total_tokens"]
    ):
        raise RequestStopped("Inconsistent OpenRouter token usage")
    row.receipt.usage = counters
    if data.get("model") != MODEL or data.get("error") is not None:
        raise RequestStopped("Unexpected OpenRouter response")
    provider = data.get("provider")
    if isinstance(provider, str) and re.fullmatch(r"[A-Za-z0-9][-A-Za-z0-9. _/]{0,63}", provider):
        row.downstream_provider = provider
    if isinstance(data.get("id"), str):
        row.response_id = hashlib.sha256(data["id"].encode()).hexdigest()
    row.receipt.model = MODEL


class Meter(httpx2.AsyncBaseTransport):
    """Record HTTP attempts and enforce dispatch stops below SDK and harness retries."""

    def __init__(
        self,
        assignment: Assignment,
        session: str,
        stopped: Callable[[], bool],
        transport: httpx2.AsyncBaseTransport,
        record: Callable[[list[DirectRequest]], None],
    ) -> None:
        self.assignment = assignment
        self.session = session
        self.stopped = stopped
        self.transport = transport
        self.record = record
        self.rows: list[DirectRequest] = []

    @contextmanager
    def attempt(self, *, tools: int, body_bytes: int | None = None) -> Iterator[DirectRequest]:
        """Durably open one attempt, then check for revocation before sending."""
        if (
            self.stopped()
            or len(self.rows) >= self.assignment.request_limit
            or self.rows
            and self.rows[-1].status != "ok"
        ):
            raise RequestStopped("Pydantic request stop")
        route = self.assignment.route
        row = DirectRequest(
            harness=self.assignment.harness,
            started=time.time(),
            tools=tools,
            body_bytes=body_bytes,
            receipt=Measurement(
                session=self.session,
                request=f"{self.session}.{len(self.rows) + 1}",
                provider=route.provider,
                basis=route.basis,
                scope=route.scope,
            ),
        )
        self.rows.append(row)
        self.record(self.rows)
        try:
            if self.stopped():
                row.status = "unsent"
                raise RequestStopped("Pydantic dispatch was revoked")
            yield row
        finally:
            row.ended = time.time()
            self.record(self.rows)

    def _validate_openrouter(self, request: httpx2.Request) -> int:
        body = json.loads(request.content)
        if (
            request.method != "POST"
            or str(request.url) != BASE_URL + "/chat/completions"
            or body.get("model") != MODEL
            or any(key in body for key in ("models", "plugins", "web_search_options", "modalities"))
            or body.get("stream")
            or body.get("provider") != {"allow_fallbacks": False}
            or body.get("reasoning") != {"effort": EFFORT}
        ):
            raise RequestStopped("OpenRouter request differs from the qualified route")
        return len(body.get("tools", []))

    async def _codex(self, request: httpx2.Request) -> httpx2.Response:
        # Only the CLI owns refresh of its shared, single-use login. Never let a
        # worker rotate it, redirect credentials or retry a failed model send.
        if (
            self.stopped()
            or not self.rows
            or request.method != "POST"
            or str(request.url) != "https://chatgpt.com/backend-api/codex/responses"
        ):
            raise RequestStopped("Only a pinned Codex Responses request is allowed")
        row = self.rows[-1]
        body = json.loads(request.content)
        route = self.assignment.route
        if (
            row.ended is not None
            or row.body_bytes is not None
            or body.get("model") != route.model
            or body.get("reasoning", {}).get("effort") != route.effort
            or body.get("store") is not False
            or body.get("stream") is not True
            or any(tool.get("type") != "function" for tool in body.get("tools", []))
        ):
            raise RequestStopped("Unexpected Codex request")
        row.body_bytes = len(request.content)
        row.tools = len(body.get("tools", []))
        self.record(self.rows)
        if self.stopped():
            row.status = "unsent"
            raise RequestStopped("Revoked before Codex send")
        response = await self.transport.handle_async_request(request)
        row.http_status = response.status_code
        if response.status_code != 200:
            row.status = "rejected"
        return response

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        if self.assignment.route.provider == "openai-codex":
            return await self._codex(request)
        if self.assignment.route.provider != "openrouter":
            raise RequestStopped("No direct HTTP transport for the Claude Agent SDK")
        tools = self._validate_openrouter(request)
        with self.attempt(tools=tools, body_bytes=len(request.content)) as row:
            response = await self.transport.handle_async_request(request)
            row.http_status = response.status_code
            try:
                await response.aread()
            finally:
                await response.aclose()
            if response.status_code != 200:
                row.status = "rejected"
                return response
            row.status = "invalid"
            _observed(row, response.json())
            row.status = "ok"
            return response

    async def aclose(self) -> None:
        await self.transport.aclose()


def provider_model(http: httpx2.AsyncClient, api_key: str) -> OpenRouterModel:
    client = AsyncOpenAI(api_key=api_key, base_url=BASE_URL, max_retries=0, http_client=http)
    settings = OpenRouterModelSettings(
        openrouter_reasoning={"effort": EFFORT},
        extra_body={"provider": {"allow_fallbacks": False}},
    )
    return OpenRouterModel(
        MODEL, provider=OpenRouterProvider(openai_client=client), settings=settings
    )
