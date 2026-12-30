"""A fresh, role-limited tool loop. The engine retains all acceptance decisions."""

import asyncio
import tempfile
from collections.abc import Callable
from contextlib import AsyncExitStack
from copy import deepcopy
from pathlib import Path
from typing import Literal, Self

import httpx2
from openai import DEFAULT_TIMEOUT
from pydantic import BaseModel, ConfigDict, model_validator
from pydantic_ai import Agent, ModelRetry, RunContext, ToolOutput, UsageLimits
from pydantic_ai.capabilities import AbstractCapability, PrepareOutputTools, Toolset
from pydantic_ai.models import Model
from pydantic_ai.tools import ToolDefinition
from pydantic_ai.workspaces import WorkspaceBackend
from pydantic_ai_harness.coder import Coder
from pydantic_ai_harness.freehand import Freehand
from pydantic_ai_harness.shell import Shell

from factory.isolated_runs.pydantic_worker.provider import Meter, RequestStopped, provider_model
from factory.isolated_runs.pydantic_worker.subscriptions import PlanModel, claude_model, codex_model
from factory.runtime.contracts import FindingUpdate, Nonblank, UnsuccessfulAttempt, WriteOffer

TRANSCRIPT_PATH = ".pydantic-ai-harness/transcript.json"


def report_tools(_ctx: RunContext[None], tools: list[ToolDefinition]) -> list[ToolDefinition]:
    """Use minLength on the wire. Some constrained decoders full-match a search regex."""

    def expose(value: object) -> None:
        if isinstance(value, dict):
            if value.get("pattern") == r"\S":
                del value["pattern"]
                value["minLength"] = 1
            for child in value.values():
                expose(child)
        elif isinstance(value, list):
            for child in value:
                expose(child)

    prepared = deepcopy(tools)
    for tool in prepared:
        expose(tool.parameters_json_schema)
    return prepared


class AuthorReport(BaseModel):
    """Return only author evidence. The controller binds identities and snapshots."""

    model_config = ConfigDict(extra="forbid", strict=True)
    stage_result: Literal[
        "WRITES_READY",
        "FAIL_CODE",
        "FAIL_TEST",
        "BLOCKED_USER_INPUT",
        "BLOCKED_TOOL_ERROR",
        "NEEDS_PLANNING",
    ]
    evidence: Nonblank | None = None
    summary: Nonblank
    write_result: WriteOffer | None = None
    finding_updates: list[FindingUpdate] | None = None
    unsuccessful_attempt: UnsuccessfulAttempt | None = None

    @property
    def outcome(self) -> Literal["PASS", "FAIL", "BLOCKED"]:
        if self.stage_result == "WRITES_READY":
            return "PASS"
        return "FAIL" if self.stage_result in ("FAIL_CODE", "FAIL_TEST") else "BLOCKED"

    @model_validator(mode="after")
    def validate_evidence(self) -> Self:
        if self.outcome == "PASS":
            offer = self.write_result
            if (
                not offer
                or not offer.get("code")
                or not offer.get("tests")
                or bool(offer.get("docs")) == bool(offer.get("docs_current"))
                or self.unsuccessful_attempt is not None
            ):
                raise ValueError("PASS needs code, tests and exactly one of docs or docs_current")
        elif self.outcome == "FAIL":
            if self.unsuccessful_attempt is None:
                raise ValueError("Describe the unsuccessful attempt")
        elif not self.evidence or self.unsuccessful_attempt is not None:
            raise ValueError("Supply evidence of the blocker without an unsuccessful_attempt")
        return self


def _writer_capability(capability: AbstractCapability[None]) -> AbstractCapability[None] | None:
    """Replace the bundled shell and its guidance together before building the agent."""
    # Harness instructions= appends to guidance that permits background work or a text exit.
    if capability.id in {"coder_instructions", "freehand_instructions"}:
        return None
    if not isinstance(capability, Shell):
        return capability
    shell = Shell[None](tools=["run_command"], denied_commands=[], allow_interactive=True)
    return Toolset(shell.get_toolset().renamed({"shell": "run_command"}))


async def _watch(stopped: Callable[[], bool]) -> None:
    while not stopped():
        await asyncio.sleep(0.1)


async def run_agent(
    prompt: str,
    workspace: WorkspaceBackend,
    api_key: str,
    meter: Meter,
) -> AuthorReport:
    assignment = meter.assignment
    if meter.stopped() or meter.rows:
        raise RequestStopped("Revoked or reused assignment")
    route = assignment.route
    if bool(api_key) != (route.provider == "openrouter"):
        raise RequestStopped("Credential differs from the selected plan")
    capability = (
        Coder[None](repo_context=False, skills=False, sub_agents=False)
        if assignment.harness == "coder"
        else Freehand[None](transcript_path=TRANSCRIPT_PATH)
    )
    tools = capability.visit_and_replace(_writer_capability)
    assert tools is not None
    instructions = "Run shell commands in the foreground. Leave no background processes."
    if assignment.harness == "freehand":
        instructions += (
            f" Your editable context is a JSON array of Pydantic AI messages at {TRANSCRIPT_PATH}."
            " Edits take effect next turn. Preserve the assignment and its constraints."
        )
    async with (
        AsyncExitStack() as resources,
        httpx2.AsyncClient(
            transport=meter,
            trust_env=False,
            follow_redirects=False,
            timeout=DEFAULT_TIMEOUT,
        ) as client,
    ):
        model: Model
        if route.provider == "openrouter":
            model = provider_model(client, api_key)
        elif route.provider == "openai-codex":
            model = PlanModel(codex_model(route, client), meter)
        else:
            cwd = resources.enter_context(tempfile.TemporaryDirectory(prefix="factory-claude-"))
            model = PlanModel(claude_model(route, Path(cwd)), meter)
        turn_timeout = DEFAULT_TIMEOUT.read
        assert turn_timeout is not None
        agent: Agent[None, AuthorReport] = Agent(
            model,
            name="implementer",
            instructions=instructions,
            output_type=ToolOutput(AuthorReport, name="return_report"),
            capabilities=[tools, PrepareOutputTools[None](report_tools)],
            retries={"tools": 0, "output": 1},
            max_tool_concurrency=1,
            model_settings={"request_timeout": turn_timeout},
        )

        @agent.output_validator
        def scoped(report: AuthorReport) -> AuthorReport:
            from factory.runtime.reports.write_handoff import validate_scope

            if report.write_result is not None:
                try:
                    validate_scope(
                        report.write_result, set(assignment.owned), set(assignment.tests)
                    )
                except ValueError as exc:
                    raise ModelRetry(str(exc)) from None
            return report

        await resources.enter_async_context(agent)
        task = asyncio.create_task(
            agent.run(
                prompt,
                workspace=workspace,
                usage_limits=UsageLimits(request_limit=assignment.request_limit),
            )
        )
        stop = asyncio.create_task(_watch(meter.stopped))
        try:
            done, _ = await asyncio.wait([task, stop], return_when=asyncio.FIRST_COMPLETED)
            if stop in done or meter.stopped():
                raise RequestStopped("Assignment revoked")
            return task.result().output
        finally:
            stop.cancel()
            task.cancel()
            await asyncio.gather(stop, task, return_exceptions=True)
