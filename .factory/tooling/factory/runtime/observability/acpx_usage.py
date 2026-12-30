"""Best-effort ACPX session usage projection for a terminal archive."""

import subprocess
import time
from pathlib import Path
from typing import Annotated, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from factory.integrations.acpx import CLIENT_COMMAND, CLIENT_DIRECTORY, client_path, pinned_client
from factory.project.profile_io import bound_project_locations
from factory.runtime.contracts import Config, Dispatch, LedgerEvent, State
from factory.runtime.observability.usage import (
    Basis,
    DirectRequest,
    Measurement,
    NativeObservation,
    archived_receipts,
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


class ManagedUsageReceipt(Owned):
    collection: Literal["ok", "unavailable"]
    collection_error: (
        Literal["session_identity_unavailable", "rollout_unavailable", "response_usage_unavailable"]
        | None
    ) = None
    request_token_usage: dict[str, Usage] = Field(default_factory=dict)
    acpxRecordId: str | None = None
    acpSessionId: str | None = None
    basis: Basis = "unknown"
    counter_scope: Literal["acp_request", "model_response"] | None = None
    tool_calls: Annotated[int, Field(ge=0)] | None = None
    model_calls: Annotated[int, Field(ge=0)] | None = None
    cumulative_cost: Cost | None = None
    effective_model: str | None = None
    effective_effort: str | None = None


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
    effective_effort: str | None = None
    managed_usage: ManagedUsageReceipt | None = None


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


def _review_attempt(event: LedgerEvent) -> Attempt:
    return Attempt(
        node_id=event["node"],
        dispatch_id=event["dispatch_id"],
        agent=event["node"],
        role=event["role"],
        transport="acp",
        requested_model=event["model"],
        requested_effort=event["effort"],
    )


def _managed_session_usage(sessions: dict[tuple[str, str, str], Session], state: State) -> None:
    events = state["events"]
    for event in events:
        if event["event"] == "managed_review_usage":
            cwd, connection, handle = state["workspace"], event["connection"], event["handle"]
            sessions.setdefault(
                (cwd, connection, handle),
                Session(
                    name=handle, connection=connection, cwd=cwd, attempts=[_review_attempt(event)]
                ),
            )
    receipts = {
        (event.get("dispatch_id"), event.get("handle")): event["managed_acpx_usage"]
        for event in events
        if event.get("managed_acpx_usage") is not None
    }
    for session in sessions.values():
        usage: dict[str, Usage] = {}
        bases: set[Basis] = set()
        complete = True
        for attempt in session.attempts:
            try:
                receipt = ManagedUsageReceipt.model_validate(
                    receipts.get((attempt.dispatch_id, session.name))
                )
            except ValidationError:
                complete = False
                continue
            complete = complete and receipt.collection == "ok"
            attempt.managed_usage = receipt
            if receipt.effective_model is not None:
                attempt.effective_model = receipt.effective_model
            if receipt.effective_effort is not None:
                attempt.effective_effort = receipt.effective_effort
            if receipt.basis != "unknown":
                bases.add(receipt.basis)
            usage.update(
                {
                    f"{attempt.dispatch_id}:{request}": values
                    for request, values in receipt.request_token_usage.items()
                    if values.model_fields_set
                }
            )
        if usage:
            session.request_token_usage = usage
            if len(bases) == 1:
                session.usage_basis = next(iter(bases))
            if session.usage_basis != "unknown":
                session.normalized_usage = {
                    key: fields
                    for key, value in usage.items()
                    if "input_tokens" in (fields := session.prompt_counters(value))
                }
        if usage and complete:
            session.collection = "ok"
        else:
            session.collection_error = "unavailable"


def review_usage_sessions(
    sessions: list[Session], events: list[LedgerEvent], workspace: str
) -> list[Session]:
    """Read Review receipt owners omitted by the published archive projection."""
    by_session = {(s.cwd, s.connection, s.name): s for s in sessions}
    for event in events:
        if event["event"] != "managed_review_usage":
            continue
        key = workspace, event["connection"], event["handle"]
        session = by_session.get(key)
        if session is not None and any(
            attempt.dispatch_id == event["dispatch_id"] for attempt in session.attempts
        ):
            continue
        attempt = _review_attempt(event)
        try:
            attempt.managed_usage = ManagedUsageReceipt.model_validate(
                event.get("managed_acpx_usage")
            )
        except ValidationError:
            pass
        if session is None:
            session = Session(
                cwd=workspace,
                connection=event["connection"],
                name=event["handle"],
                collection=attempt.managed_usage.collection
                if attempt.managed_usage
                else "unavailable",
            )
        by_session[key] = session.model_copy(update={"attempts": [*session.attempts, attempt]})
    return list(by_session.values())


def native_usage(events: list[LedgerEvent]) -> list[NativeObservation]:
    result: list[NativeObservation] = []
    direct_slots: dict[tuple[str, str], int] = {}
    for event in events:
        if not (dispatch := event.get("dispatch_id")) or not (node := event.get("node")):
            continue
        for raw in event.get("pydantic_requests", []):
            direct = DirectRequest.model_validate(raw)
            observation = NativeObservation.from_receipt(dispatch, node, direct.receipt)
            observation.direct = direct
            key = direct.receipt.session, direct.receipt.request
            if key in direct_slots:
                index = direct_slots[key]
                old = result[index]
                if old == observation:
                    continue
                if (
                    old.dispatch != dispatch
                    or old.node != node
                    or old.direct is None
                    or old.direct.status != "unknown"
                    or old.direct.started != direct.started
                ):
                    raise ValueError("Conflicting direct usage evidence")
                result[index] = observation
            else:
                direct_slots[key] = len(result)
                result.append(observation)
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
) -> tuple[str, str, str, str | None] | None:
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
        if bound_project_locations(cwd) is not None:
            # Keep the observed session even when its current executable cannot be verified.
            try:
                pinned = str(pinned_client(command, Path(config["_path"]).parent))
            except ValueError, OSError:
                return cwd, alias, name, None
            return cwd, alias, name, pinned if argv[0] == pinned else None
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
    commands: dict[tuple[str, str, str], str | None],
    probe: SessionProbe,
) -> None:
    deadline = time.monotonic() + 10.0
    for key, session in sessions.items():
        command = commands[key]
        if command is None:
            session.collection_error = "identity_mismatch"
            continue
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            session.collection_error = "budget_exhausted"
            continue
        try:
            response = probe(
                [
                    command,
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
    commands: dict[tuple[str, str, str], str | None] = {}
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
        if commands.setdefault(key, command) != command:
            commands[key] = None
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
    if state.get("managed_intake_sha256") or state.get("pilot_bundle_sha256"):
        _managed_session_usage(sessions, state)
    else:
        _collect_session_usage(sessions, commands, acpx_session_probe if probe is None else probe)
    native = archived_receipts(native_usage(state["events"]))
    archive = ArchiveUsage(
        run_id=state["run_id"],
        project_id=state["config"]["_project"]["data"]["id"],
        sessions=list(sessions.values()),
    )
    if native:
        archive.native = native
    return archive.model_dump(exclude_unset=True)
