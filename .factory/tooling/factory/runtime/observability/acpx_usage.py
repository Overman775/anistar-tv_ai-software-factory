"""Best-effort ACPX session usage projection for a terminal archive."""

import subprocess
import time
from pathlib import Path
from typing import Annotated, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from factory.integrations.acpx import CLIENT_COMMAND, CLIENT_DIRECTORY, client_path
from factory.runtime.contracts import Config, Dispatch, LedgerEvent, State
from factory.runtime.observability.usage import (
    Basis,
    Measurement,
    NativeObservation,
    counters,
)
from factory.runtime.observability.usage import (
    Usage as Usage,
)


class ExternalModel(BaseModel):
    model_config = ConfigDict(strict=True, extra="ignore", allow_inf_nan=False)


class ExternalCost(ExternalModel):
    amount: Annotated[int | float, Field(ge=0)] | None = None
    currency: str | None = None


class ExternalUsage(Usage):
    model_config = ConfigDict(strict=True, extra="ignore", allow_inf_nan=False)


class Record(ExternalModel):
    name: str
    cwd: str
    acpxRecordId: str
    acpSessionId: str
    agentSessionId: str | None = None
    request_token_usage: dict[str, ExternalUsage] | None = None
    cumulative_cost: ExternalCost | None = None


class Owned(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", allow_inf_nan=False)


class Cost(ExternalCost):
    model_config = ConfigDict(strict=True, extra="forbid", allow_inf_nan=False)


class Attempt(Owned):
    node_id: str
    dispatch_id: str
    agent: str
    role: str
    harness: str | None = None
    transport: Literal["acp"]
    requested_model: str | None = None
    requested_effort: str | None = None
    effective_model: str | None = None


class Session(Owned):
    name: str
    connection: str
    cwd: str
    acpx_record_id: str | None = None
    acp_session_id: str | None = None
    agent_session_id: str | None = None
    attempts: list[Attempt] = Field(default_factory=list)
    request_token_usage: dict[str, Usage] | None = None
    usage_basis: Basis = "unknown"
    normalized_usage: dict[str, dict[str, int | None]] | None = None
    cumulative_cost: Cost | None = None
    collection: Literal["ok", "unavailable"] = "unavailable"
    collection_error: (
        Literal[
            "budget_exhausted",
            "timeout",
            "command_failed",
            "unavailable",
            "invalid_response",
            "identity_mismatch",
        ]
        | None
    ) = None

    def prompt_counters(self, raw: Usage) -> dict[str, int | None]:
        fields = counters(raw, self.usage_basis)
        if "input_tokens" not in fields:
            fields["reported_total_tokens"] = fields.pop("total_tokens")
        return fields


class ArchiveUsage(Owned):
    run_id: str
    project_id: str
    sessions: list[Session]
    native: list[NativeObservation] = Field(default_factory=list)


def native_usage(events: list[LedgerEvent]) -> list[NativeObservation]:
    result = []
    for event in events:
        if not (dispatch := event.get("dispatch_id")) or not (node := event.get("node")):
            continue
        for raw in event.get("usage", []):
            row = Measurement.model_validate(raw)
            result.append(NativeObservation.from_receipt(dispatch, node, row))
    return result


def _dispatches(state: State) -> dict[str, Dispatch]:
    result: dict[str, Dispatch] = {}
    for event in state["events"]:
        previous = event.get("previous")
        if isinstance(previous, dict) and "dispatch_id" in previous:
            # The discriminated history is validated as part of the ledger state.
            from typing import cast

            dispatch = cast(Dispatch, previous)
            if dispatch.get("dispatch_id"):
                result[dispatch["dispatch_id"]] = dispatch
        for dispatch in event.get("previous_nodes", {}).values():
            if dispatch.get("dispatch_id"):
                result[dispatch["dispatch_id"]] = dispatch
    for dispatch in state["nodes"].values():
        if dispatch.get("dispatch_id"):
            result[dispatch["dispatch_id"]] = dispatch
    return result


class SessionProbe(Protocol):
    def __call__(
        self, argv: list[str], /, *, cwd: str, timeout: float
    ) -> subprocess.CompletedProcess[str]: ...


def acpx_session_probe(
    argv: list[str], cwd: str, timeout: float
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        argv, cwd=cwd, capture_output=True, text=True, check=True, timeout=timeout
    )


def _session_command(
    argv: list[str], operation: str, config: Config
) -> tuple[str, str, str, str] | None:
    try:
        cwd = argv[argv.index("--cwd") + 1]
        if operation == "create":
            alias, name = argv[-5], argv[-1]
            if argv[-4:-1] != ["sessions", "new", "--name"]:
                return None
        elif operation in {"show", "close"}:
            alias, name = argv[-4], argv[-1]
            if argv[-3:-1] != ["sessions", operation]:
                return None
        elif operation in {"prompt", "cancel", "status"}:
            marker = -6 if operation == "prompt" else -4
            alias, name = argv[marker], argv[marker + 3]
            if argv[marker + 1 : marker + 3] != [operation, "-s"]:
                return None
        else:
            return None
        acpx = config.get("acpx")
        if acpx is None or alias not in acpx["connections"]:
            return None
        command = acpx["command"]
        if command == CLIENT_COMMAND:
            command = str(client_path(Path(config["_path"]).parent / CLIENT_DIRECTORY))
        elif "/" in command or "\\" in command:
            executable = Path(command).expanduser()
            command = str(
                executable
                if executable.is_absolute()
                else Path(config["_path"]).parent / executable
            )
        return cwd, alias, name, command
    except ValueError, IndexError:
        return None


def _collect_session_usage(
    sessions: dict[tuple[str, str, str], Session],
    commands: dict[tuple[str, str, str], str],
    probe: SessionProbe,
) -> None:
    deadline = time.monotonic() + 10.0
    for key, session in sessions.items():
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            session.collection_error = "budget_exhausted"
            continue
        try:
            response = probe(
                [
                    commands[key],
                    "--cwd",
                    session.cwd,
                    "--format",
                    "json",
                    session.connection,
                    "sessions",
                    "show",
                    session.name,
                ],
                cwd=session.cwd,
                timeout=min(2.0, remaining),
            )
            response.check_returncode()
            record = Record.model_validate_json(response.stdout)
            if record.name != session.name or Path(record.cwd) != Path(session.cwd):
                session.collection_error = "identity_mismatch"
                continue
            session.acpx_record_id = record.acpxRecordId
            session.acp_session_id = record.acpSessionId
            session.agent_session_id = record.agentSessionId
            if record.request_token_usage is not None:
                session.request_token_usage = {
                    key: Usage.model_validate(value.model_dump(exclude_unset=True))
                    for key, value in record.request_token_usage.items()
                }
                if session.usage_basis != "unknown":
                    session.normalized_usage = {
                        key: fields
                        for key, value in session.request_token_usage.items()
                        if "input_tokens" in (fields := session.prompt_counters(value))
                    }
            if record.cumulative_cost is not None:
                session.cumulative_cost = Cost.model_validate(
                    record.cumulative_cost.model_dump(exclude_unset=True)
                )
            session.collection = "ok"
        except subprocess.TimeoutExpired:
            session.collection_error = "timeout"
        except subprocess.SubprocessError:
            session.collection_error = "command_failed"
        except OSError:
            session.collection_error = "unavailable"
        except ValidationError, ValueError:
            session.collection_error = "invalid_response"


def collect(state: State, *, probe: SessionProbe | None = None) -> dict[str, object]:
    """Capture observed sessions once each, with 2 s per call and 10 s total."""
    dispatches = _dispatches(state)
    commands: dict[tuple[str, str, str], str] = {}
    bases: dict[tuple[str, str, str], set[Basis]] = {}
    sessions: dict[tuple[str, str, str], Session] = {}
    bound_models: dict[tuple[str, str], str] = {}
    historical: list[Config] = []
    config = state["config"]
    for event in reversed(state["events"]):
        historical.append(config)
        if "previous_config" in event:
            config = event["previous_config"]
    for event, config in zip(state["events"], reversed(historical), strict=True):
        node = event.get("node")
        dispatch_id = event.get("dispatch_id")
        if (
            event["event"] == "bound"
            and node
            and dispatch_id
            and event.get("model")
            and event.get("handle")
        ):
            bound_models[(dispatch_id, event["handle"])] = event["model"]
        if event["event"] != "transport_requested" or not node:
            continue
        argv = event.get("argv", [])
        parsed = _session_command(argv, event["operation"], config)
        if parsed is None:
            continue
        cwd, alias, name, command = parsed
        if cwd != state["workspace"]:
            continue
        key = (cwd, alias, name)
        acpx = config.get("acpx")
        connection = acpx["connections"].get(alias) if acpx else None
        basis: Basis = connection.get("usage_basis", "unknown") if connection else "unknown"
        bases.setdefault(key, set()).add(basis)
        session = sessions.setdefault(
            key,
            Session(
                name=name,
                connection=alias,
                cwd=cwd,
                attempts=[],
                collection="unavailable",
            ),
        )
        commands[key] = command
        dispatch = dispatches.get(dispatch_id or "")
        if (
            not dispatch_id
            or not dispatch
            or "assignment" not in dispatch
            or dispatch.get("handle", name) != name
        ):
            continue
        assignment = dispatch["assignment"]
        agent = assignment["node"].get("agent")
        profile_name = assignment["agent"]["profile"]
        if not agent:
            continue
        profile = config["profiles"].get(profile_name)
        if profile is not None and profile.get("connection") != alias:
            profile = None
        model = (
            argv[argv.index("--model") + 1]
            if "--model" in argv and argv.index("--model") + 1 < len(argv)
            else None
        )
        effort = config["models"][profile["model"]].get("effort") if profile else None
        attempt = Attempt(
            transport="acp",
            node_id=node,
            dispatch_id=dispatch_id,
            agent=agent,
            role=assignment["agent"]["role"],
            harness=profile.get("harness") if profile else None,
            requested_model=model,
            requested_effort=effort,
        )
        previous = next((a for a in session.attempts if a.dispatch_id == dispatch_id), None)
        if previous is None:
            session.attempts.append(attempt)
        elif effort is not None:
            previous.requested_effort = effort
    for key, session in sessions.items():
        if bases[key] == {"opencode-acp-usage-v1"}:
            session.usage_basis = "opencode-acp-usage-v1"
        for attempt in session.attempts:
            bound_key = (attempt.dispatch_id, session.name)
            if bound_key in bound_models:
                attempt.effective_model = bound_models[bound_key]
    _collect_session_usage(sessions, commands, acpx_session_probe if probe is None else probe)
    native = native_usage(state["events"])
    archive = ArchiveUsage(
        run_id=state["run_id"],
        project_id=state["config"]["_project"]["data"]["id"],
        sessions=list(sessions.values()),
    )
    if native:
        archive.native = native
    return archive.model_dump(exclude_unset=True)
