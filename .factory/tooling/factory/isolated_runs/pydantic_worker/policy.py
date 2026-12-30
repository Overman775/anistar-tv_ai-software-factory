"""Bind one model and account type to each Local writer assignment."""

import json
import os
import re
import subprocess
import tempfile
from collections.abc import Mapping
from importlib.metadata import distribution
from pathlib import Path
from typing import Final, Literal, Self, cast

from pydantic import BaseModel, ConfigDict, Field, model_validator

from factory.runtime.contracts import ModelLimits

MODEL = "deepseek/deepseek-v4.1-flash-1214"
ROUTE = "openrouter/" + MODEL
EFFORT: Final = "max"
type Harness = Literal["coder", "freehand"]
type Provider = Literal["openrouter", "openai-codex", "claude-agent"]


class Route(BaseModel):
    """The provider prefix is the explicit choice of billing account."""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)
    id: str
    effort: Literal["low", "medium", "high", "xhigh", "max"]
    limits: ModelLimits = Field(default_factory=ModelLimits)

    @property
    def provider(self) -> Provider:
        return cast(Provider, self.id.partition("/")[0])

    @property
    def model(self) -> str:
        return self.id.partition("/")[2]

    @property
    def basis(self) -> Literal["openrouter-v1", "codex", "claude"]:
        if self.provider == "openrouter":
            return "openrouter-v1"
        return "claude" if self.provider == "claude-agent" else "codex"

    @property
    def scope(self) -> Literal["request", "turn"]:
        return "turn" if self.provider == "claude-agent" else "request"

    @model_validator(mode="after")
    def validate_route(self) -> Self:
        if self.id == ROUTE and self.effort == EFFORT:
            if "max_plan_tokens" in self.limits:
                raise ValueError("max_plan_tokens requires a subscription")
            return self
        if (
            self.effort in {"low", "medium", "high", "xhigh"}
            and (
                re.fullmatch(r"openai-codex/gpt-[0-9]+(?:\.[0-9]+)?(?:-[a-z0-9]+)*", self.id)
                or re.fullmatch(r"claude-agent/claude-[a-z]+-[0-9]+(?:-[0-9]+)*", self.id)
            )
            and len(self.id) <= 96
        ):
            return self
        raise ValueError("Unsupported Pydantic provider, model ID or effort")


class Assignment(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)
    harness: Harness
    route: Route
    source_hash: str
    owned: list[str]
    tests: list[str]

    @property
    def request_limit(self) -> int:
        """Use the same request ceiling in the SDK, transport and receipts."""
        from pydantic_ai import UsageLimits

        limit = UsageLimits().request_limit
        if limit is None:
            raise ValueError("A finite SDK request limit is required")
        return limit


def validate_profile(profile: Mapping[str, object], model: Mapping[str, object]) -> Route:
    if (
        profile.get("role") != "roles/implementer.md"
        or profile.get("runner") != "pydantic"
        or profile.get("harness") not in {"coder", "freehand"}
        or profile.get("enforcement") != "instructions"
        or profile.get("mcp")
        or profile.get("capabilities") != dict(read=True, edit=True, commands=True, web=False)
    ):
        raise ValueError(
            "Pydantic requires an Implementer with read, edit, commands and no web or MCP"
        )
    return Route.model_validate(model)


def claude_executable() -> str:
    path = distribution("claude-agent-sdk").locate_file("claude_agent_sdk/_bundled/claude")
    if not os.access(str(path), os.X_OK):
        raise ValueError("Claude Agent SDK requires its bundled Claude Code")
    return str(path)


def check_login(provider: Provider, search_path: str | None = None) -> None:
    """Check the selected account with no project settings, API keys or provider overrides."""
    if provider == "openrouter":
        if not os.environ.get("OPENROUTER_API_KEY", "").strip():
            raise ValueError("Pydantic controller requires OPENROUTER_API_KEY")
        return
    env = {"HOME": str(Path.home()), "PATH": search_path or os.environ.get("PATH", os.defpath)}
    if provider == "openai-codex":
        if home := os.environ.get("CODEX_HOME"):
            env["CODEX_HOME"] = home
        cli_home = Path(env.get("CODEX_HOME", str(Path.home() / ".codex")))
        if not cli_home.is_absolute() or not (cli_home / "auth.json").is_file():
            raise ValueError("openai-codex requires a ChatGPT file login in CODEX_HOME")
        command = ["codex", "login", "status"]
    else:
        env["CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"] = "1"
        command = [claude_executable(), "--setting-sources", "", "auth", "status", "--json"]
    try:
        with tempfile.TemporaryDirectory() as cwd:
            status = subprocess.run(
                command,
                cwd=cwd,
                env=env,
                capture_output=True,
                stdin=subprocess.DEVNULL,
                check=False,
                timeout=15,
            )
    except OSError, subprocess.SubprocessError:
        raise ValueError(f"Cannot check {provider} login") from None
    if provider == "openai-codex":
        if status.returncode or b"Logged in using ChatGPT" not in (status.stdout + status.stderr):
            raise ValueError("openai-codex requires codex login using ChatGPT")
    else:
        try:
            info = json.loads(status.stdout)
        except ValueError:
            raise ValueError("Invalid Claude Code login status") from None
        if (
            status.returncode
            or not isinstance(info, dict)
            or info.get("loggedIn") is not True
            or info.get("authMethod") != "claude.ai"
            or info.get("apiProvider") != "firstParty"
            or not info.get("subscriptionType")
        ):
            raise ValueError(
                "claude-agent requires a personal Claude plan login without proxy settings"
            )
