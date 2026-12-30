"""Subscription-backed model turns. No API-key routing, price estimates or account switching."""

import hashlib
from pathlib import Path

import httpx2
from pydantic_ai.messages import ModelMessage, ModelResponse
from pydantic_ai.models import Model, ModelRequestParameters
from pydantic_ai.models.wrapper import WrapperModel
from pydantic_ai.settings import ModelSettings

from factory.isolated_runs.pydantic_worker.policy import Route, claude_executable
from factory.isolated_runs.pydantic_worker.provider import Meter, RequestStopped
from factory.runtime.observability.usage import Usage


def codex_model(route: Route, http: httpx2.AsyncClient) -> Model:
    from pydantic_ai.models.openai import OpenAIResponsesModelSettings
    from pydantic_ai.models.openai_codex import OpenAICodexModel
    from pydantic_ai.providers.openai_codex import OpenAICodexProvider

    provider = OpenAICodexProvider(http_client=http)
    provider.client.max_retries = 0
    return OpenAICodexModel(
        route.model,
        provider=provider,
        settings=OpenAIResponsesModelSettings(openai_reasoning_effort=route.effort, max_retries=0),
    )


def claude_model(route: Route, directory: Path) -> Model:
    from pydantic_ai.models.claude_agent import ClaudeAgentModel, ClaudeAgentModelSettings
    from pydantic_ai.providers.claude_agent import ClaudeAgentProvider

    return ClaudeAgentModel(
        route.model,
        provider=ClaudeAgentProvider(cli_path=claude_executable(), cwd=directory),
        settings=ClaudeAgentModelSettings(
            max_retries=0,
            anthropic_effort=route.effort,
            claude_agent_inherit_mcp_servers=False,
            claude_agent_keep_transcripts=False,
        ),
    )


def _usage(response: ModelResponse, *, claude: bool) -> Usage:
    """Pydantic includes cache reads and writes in input for both SDKs."""
    usage = response.usage
    if (
        usage.unmeasured_requests
        or usage.total_tokens <= 0
        or usage.output_reasoning_tokens > usage.output_tokens
        or usage.cache_write_tokens + usage.cache_read_tokens > usage.input_tokens
    ):
        raise RequestStopped("Missing or inconsistent subscription usage")
    incoming = usage.input_tokens
    if claude:
        incoming -= usage.cache_write_tokens + usage.cache_read_tokens
    return Usage(
        input_tokens=incoming,
        output_tokens=usage.output_tokens,
        cache_read_input_tokens=usage.cache_read_tokens,
        cache_creation_input_tokens=usage.cache_write_tokens,
        total_tokens=usage.total_tokens,
        thought_tokens=usage.output_reasoning_tokens,
    )


class PlanModel(WrapperModel):
    """Journal each SDK turn before starting it, including failed and interrupted calls."""

    def __init__(self, wrapped: Model, meter: Meter):
        super().__init__(wrapped)
        self.meter = meter
        self.tokens = 0

    async def request(
        self,
        messages: list[ModelMessage],
        model_settings: ModelSettings | None,
        model_request_parameters: ModelRequestParameters,
    ) -> ModelResponse:
        meter = self.meter
        route = meter.assignment.route
        token_limit = route.limits.get("max_plan_tokens")
        claude = route.provider == "claude-agent"
        if route.provider == "openrouter" or (
            token_limit is not None and self.tokens >= token_limit
        ):
            raise RequestStopped("Subscription request stop")
        with meter.attempt(tools=len(model_request_parameters.tool_defs)) as row:
            response = await self.wrapped.request(
                messages, model_settings, model_request_parameters
            )
            row.status = "invalid"
            row.receipt.usage = _usage(response, claude=claude)
            if response.model_name != route.model or not claude and row.http_status != 200:
                raise RequestStopped("Subscription response differs from selected route")
            row.receipt.model = response.model_name
            if response.provider_response_id:
                row.response_id = hashlib.sha256(response.provider_response_id.encode()).hexdigest()
            self.tokens += response.usage.total_tokens
            row.status = "ok"
            if token_limit is not None and self.tokens > token_limit:
                raise RequestStopped("Subscription token budget exceeded")
            return response
