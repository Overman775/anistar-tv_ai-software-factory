#!/usr/bin/env python3
"""ACP transport helper. Reservation and acceptance belong to the workflow ledger."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import stat
import subprocess

# Direct CLI execution and import-by-path use the same tool modules.
import sys
import tempfile
from contextlib import ExitStack, nullcontext
from dataclasses import asdict, dataclass
from hashlib import sha256
from pathlib import Path
from typing import IO, Any, Literal, NotRequired, Protocol, TypedDict
from uuid import uuid4

from factory.cli_output import emit_error
from factory.database.sqlite.adapter import storage_directory, storage_file, storage_lock
from factory.diagnostics.events import event
from factory.diagnostics.records import error_code
from factory.integrations.acpx import CLIENT_COMMAND, pinned_client
from factory.integrations.contracts import IntegrationError
from factory.isolated_runs.binding import (
    control_directory,
    mutation,
    require_worker_confirmation,
    runtime_fingerprint,
)
from factory.isolated_runs.linux_supervisor import __file__ as mcp_bridge
from factory.isolated_runs.linux_supervisor import supervised_effort_option
from factory.logging_config import finish, initialize
from factory.maintenance import runtime_use
from factory.paths import FACTORY_ROOT
from factory.project.profile_io import bound_project_locations
from factory.runtime.contracts import (
    Acpx,
    Config,
    Connection,
    Dispatch,
    Node,
    PacketRef,
    Profile,
    State,
    WorkerTransportCapabilities,
    agent_key,
)
from factory.runtime.history.artifact_ref import Artifact
from factory.runtime.packets.content import (
    PACKET_REFERENCE,
    PILOT_TOOL_REPORT_COMMAND,
    PacketDocument,
    acknowledgement,
    freeze_packet,
    materialize_packet,
    packet_chunks,
    packet_confirmed,
    read_packet_document,
)
from factory.runtime.packets.delivery import VerifiedContinuity
from factory.runtime.scheduling.attempt_graph import advance
from factory.runtime.scheduling.run_sessions import RunSessions
from factory.runtime.transitions.packets import prepare_packet, protected_packet_prompt
from factory.runtime.transport import streams as transport_streams
from factory.runtime.transport.evidence import (
    accepted_prompt,
    prompt_request,
    recorded_prompt_return,
)
from factory.runtime.workflow import Ledger
from factory.runtime.workflow_config import (
    check_capabilities,
    check_config,
    load_config,
)
from factory.runtime.workflow_core import (
    Invalid,
    atomic_json,
    graph_identity,
    lock,
    read_json,
    require,
)
from factory.runtime.workflow_core import relative as relative
from factory.runtime.workspace import check_workspace


class TransportResult(Protocol):
    @property
    def returncode(self) -> int: ...


class TransportRunner(Protocol):
    def __call__(
        self,
        args: list[str],
        /,
        *,
        cwd: Path,
        stdout: IO[str],
        stderr: IO[str],
        check: Literal[False],
    ) -> TransportResult: ...


class ContextNotRetained(Invalid):
    """The current bound worker could not prove its preceding assignment was retained."""


@dataclass(frozen=True)
class AcpxSessionIdentity:
    """Identity observed in the pinned client's named session record."""

    name: str
    workspace: str
    record_id: str
    provider_id: str
    model: str
    harness_session: str | None = None

    def fingerprint(self) -> str:
        return graph_identity(asdict(self))

    @classmethod
    def from_show(cls, raw: object) -> AcpxSessionIdentity | None:
        if not isinstance(raw, dict) or raw.get("closed") is not False:
            return None
        details = raw.get("acpx")
        if not isinstance(details, dict):
            return None
        name, cwd, record, provider, model = (
            raw.get("name"),
            raw.get("cwd"),
            raw.get("acpxRecordId"),
            raw.get("acpSessionId"),
            details.get("current_model_id"),
        )
        harness = raw.get("agentSessionId")
        if not (
            isinstance(name, str)
            and name
            and isinstance(cwd, str)
            and cwd
            and isinstance(record, str)
            and record
            and isinstance(provider, str)
            and provider
            and isinstance(model, str)
            and model
            and (harness is None or isinstance(harness, str) and harness)
        ):
            return None
        return cls(name, cwd, record, provider, model, harness)


def observe_continuity(
    ledger: Ledger,
    node_id: str,
    parent: PacketRef,
    *,
    current: AcpxSessionIdentity,
    retained_ack: str,
    capabilities: WorkerTransportCapabilities,
) -> VerifiedContinuity | None:
    """A trusted adapter supplies a receipt observed in the current retained session.

    A client session record or a supported resume command alone does not prove that
    the receiving backend retained the previous assignment.
    """
    state = ledger.read()
    node, profile, _, session = assignment(state, node_id)
    dispatch = state["nodes"][node_id]
    if (
        not (
            capabilities.continued_identity
            and capabilities.context_retention
            and capabilities.ordered_delivery
            and capabilities.stop
        )
        or (current.name, current.workspace, current.model)
        != (session, str(ledger.root), state["config"]["models"][profile["model"]]["id"])
        or dispatch.get("handle") != session
        or dispatch.get("acpx_session_sha256") != current.fingerprint()
        or dispatch.get("status") != "running"
        or parent["run_id"] != state["run_id"]
        or parent["node_id"] != node_id
        or state.get("packet_hashes", {}).get(parent["path"]) != parent["sha256"]
    ):
        return None
    document = PacketDocument.from_value(
        ledger.history.document(
            ledger.root, parent["run_id"], parent["path"], parent["sha256"], "packet"
        )
    )
    parts = packet_chunks(document.delivery_content())
    if (
        retained_ack != acknowledgement(parent, session, parts, len(parts))
        or ledger.packets.delivery_state(ledger.root, parent, len(parts), session)["acknowledged"]
        != len(parts)
        or ledger.packets.read_packet(ledger.root, parent) != document.content
    ):
        return None
    return VerifiedContinuity(
        parent, dispatch["dispatch_id"], session, state.get("epochs", {}).get(agent_key(node), 0)
    )


def uses_continuing_session(state: State, node_id: str) -> bool:
    _, _, connection, _ = assignment(state, node_id)
    return connection.get("continuing_session", False)


def _check_persistent_route(ledger: Ledger, state: State, profile: Profile) -> None:
    require(
        sys.platform in {"darwin", "linux"}
        and os.geteuid() > 0
        and os.getegid() > 0
        and control_directory() is None
        and not runtime_fingerprint(state)
        and not state.get("isolated_workers")
        and state["config"]["execution"].get("workspace", "shared") == "shared",
        "Continuing ACPX requires the shared named-session route outside a managed worker",
    )
    require(
        profile["mcp"] == ["factory.factory_dispatch"],
        "Continuing ACPX requires factory.factory_dispatch as its only declared MCP tool",
    )
    require(state["workspace"] == str(ledger.root), "Continuing ACPX workspace changed")


def _persistent_parent(
    state: State, node_id: str, session: AcpxSessionIdentity
) -> PacketRef | None:
    attempt = state["nodes"][node_id]
    previous_binding = next(
        (
            event
            for event in reversed(state["events"])
            if event["event"] == "bound"
            and event.get("handle") == session.name
            and event.get("dispatch_id") != attempt["dispatch_id"]
        ),
        None,
    )
    if previous_binding is None:
        return None
    repair = attempt.get("repair")
    previous = next(
        (
            snapshot
            for event in reversed(state["events"])
            if event["event"] == "invalidated"
            and event.get("node") == node_id
            and isinstance(snapshot := event.get("previous"), dict)
            and snapshot.get("dispatch_id") == previous_binding.get("dispatch_id")
        ),
        None,
    )
    require(
        repair is not None
        and previous_binding.get("node") == node_id
        and repair["author_dispatch_id"] == previous_binding.get("dispatch_id")
        and isinstance(previous, dict)
        and previous.get("profile") == attempt["profile"]
        and previous.get("role") == attempt["role"]
        and previous.get("acpx_session_sha256") == session.fingerprint(),
        "Prior ACP session is unproved for this repair; reconcile and replace with handoff",
    )
    assert isinstance(previous, dict)
    parent = previous.get("packet_file")
    require(
        isinstance(parent, dict)
        and previous.get("confirmed_packet_sha256") == parent.get("sha256"),
        "Previous ACP packet lacks an exact acknowledgement; reconcile and replace with handoff",
    )
    return PACKET_REFERENCE.validate_python(parent)


def executable(command: str, config_dir: str | Path) -> str:
    if command == CLIENT_COMMAND:
        return client_executable(command, Path(config_dir))
    if "/" in command or "\\" in command:
        p = Path(command).expanduser()
        p = p if p.is_absolute() else Path(config_dir) / p
        require(p.is_file() and os.access(p, os.X_OK), f"Executable unavailable: {p}")
        return str(p.resolve())
    found = shutil.which(command)
    if found is None:
        raise Invalid(f"Executable unavailable on PATH: {command}")
    return found


def client_executable(command: str, config_dir: Path) -> str:
    try:
        if command == CLIENT_COMMAND or bound_project_locations() is not None:
            return str(pinned_client(command, config_dir))
        return executable(command, config_dir)
    except IntegrationError as exc:
        raise Invalid(str(exc)) from None


def connection_directory(config_dir: Path, workspace: str | Path | None = None) -> Path:
    bound = bound_project_locations(workspace)
    return bound.workspace.root.directory if bound else config_dir


def install_connection(
    config: Config, workspace: str | Path, alias: str, *, dry_run: bool = False
) -> dict[str, Any]:
    """Explicit setup only. Preserve unrelated configuration; reject conflicts."""
    conn = config["acpx"]["connections"][alias]
    root = Path(workspace).resolve()
    config_dir = Path(config["_path"]).parent
    directory = connection_directory(config_dir, root)
    if bound_project_locations() is not None:
        client_executable(config["acpx"]["command"], config_dir)
    argv = [executable(conn["command"], directory), *conn.get("args", [])]
    target = root / ".acpxrc.json"
    guard = (
        nullcontext() if dry_run else storage_lock(root, ".factory/memory/state/acpx-setup.lock")
    )
    with guard:
        require(not target.is_symlink(), "Symlink acpx config")
        current = read_json(target) if target.exists() else {}
        require(isinstance(current, dict), "Invalid ACP settings")
        agents = current.setdefault("agents", {})
        require(isinstance(agents, dict), "Invalid ACP agents registry")
        require(
            alias not in agents or agents[alias] == {"argv": argv},
            "Existing ACP alias differs; reconcile explicitly",
        )
        result: dict[str, Any] = {"path": str(target), "agent": alias, "argv": argv}
        if dry_run:
            result["would_write"] = alias not in agents
        elif alias not in agents:
            agents[alias] = {"argv": argv}
            atomic_json(target, current)
        return result


def assignment(state: State, node_id: str) -> tuple[Node, Profile, Connection, str]:
    node = next(n for n in state["graph"]["nodes"] if n["id"] == node_id)
    agent = state["graph"]["agents"][agent_key(node)]
    profile = state["config"]["profiles"][agent["profile"]]
    require(profile["runner"] == "acpx", "Node is not assigned to ACP")
    conn = state["config"]["acpx"]["connections"][profile["connection"]]
    session = RunSessions(state).acp_name(agent_key(node))
    return node, profile, conn, session


def _check_dispatch_workspace(ledger: Ledger, state: State, conn: Connection) -> None:
    require(Path(state["workspace"]) == ledger.root, "ACP workspace differs from the run checkout")
    config = state["config"]
    check_workspace(ledger.root, config)
    require(
        conn.get("permissions") != "approve-all" or "workspace" in config["execution"],
        "ACP approve-all requires an explicit execution.workspace",
    )


def build_command(
    state: State,
    node_id: str,
    operation: str,
    prompt: str | Path | None = None,
    *,
    verified_client: str | None = None,
) -> list[str]:
    node, profile, conn, session = assignment(state, node_id)
    c = state["config"]
    if operation in {"create", "prompt"}:
        check_capabilities(profile, node)
    model = c["models"][profile["model"]]
    effort = model.get("effort")
    codex_pilot = (
        bool(runtime_fingerprint(state))
        and profile["harness"] == "codex"
        and profile["connection"] == "codex-pilot"
    )
    require(
        not effort or profile["harness"] == "opencode" or codex_pilot,
        "ACP effort needs a confirmed backend-specific mapping; not silently ignored",
    )
    command = c["acpx"]["command"]
    bound = bound_project_locations(state["workspace"])
    if verified_client is not None:
        command = verified_client
    elif command == CLIENT_COMMAND or bound is not None:
        command = client_executable(command, Path(c["_path"]).parent)
    base = [
        command,
        "--cwd",
        state["workspace"],
        "--format",
        "json",
        "--" + conn.get("permissions", "approve-reads"),
        "--non-interactive-permissions",
        "fail",
    ]
    model_id = model["id"]
    if model_id:
        base += ["--model", model_id]
    base += [profile["connection"]]
    tails = {
        "create": ["sessions", "new", "--name", session],
        "show": ["sessions", "show", session],
        "status": ["status", "-s", session],
        "prompt": ["prompt", "-s", session, "--file", str(prompt)],
        "cancel": ["cancel", "-s", session],
        "close": ["sessions", "close", session],
    }
    if operation == "set-effort":
        require(bool(effort), "No ACP effort configured")
        option = supervised_effort_option(profile["connection"]) if codex_pilot else "effort"
        return base + ["set", option, str(effort), "-s", session]
    return base + tails[operation]


def prepare_prompt(
    ledger: Ledger,
    node_id: str,
    *,
    pilot_tool: bool = False,
    managed_linux: bool = False,
    continuity: VerifiedContinuity | None = None,
) -> dict[str, Any]:
    with ledger.locked():
        s = ledger.read()
        n, v = ledger.packet_dispatch(s, node_id, runner="acpx")
        _, profile, conn, session = assignment(s, node_id)
        _check_dispatch_workspace(ledger, s, conn)
        require(not v.get("prompt_submitted"), "Prompt already submitted")
        if conn.get("continuing_session"):
            _check_persistent_route(ledger, s, profile)
            require(not pilot_tool and not managed_linux, "Continuing ACPX uses the named route")
            return {
                "session": session,
                "dispatch_id": v["dispatch_id"],
                "delivery": "protected",
                "create": build_command(s, node_id, "create"),
                "show": build_command(s, node_id, "show"),
            }
        require(continuity is None or pilot_tool, "ACP continuity requires ordered packet delivery")
        prepared = "packet_file" in v
        meta, document = freeze_packet(
            ledger.root,
            s,
            n,
            v,
            packets=ledger.packets,
            history=ledger.history,
            pilot_tool=pilot_tool,
            managed_linux=managed_linux,
            continuity=continuity,
        )
        require(
            (document.packet["report_command"] == PILOT_TOOL_REPORT_COMMAND) == pilot_tool,
            "Frozen pilot packet transport differs from the protected supervisor",
        )
        p = ledger.root / meta["path"]
        commands = {
            "create": build_command(s, node_id, "create"),
            "show": build_command(s, node_id, "show"),
            "prompt_argv": build_command(s, node_id, "prompt", p),
        }
        if not prepared:
            if pilot_tool:
                v["packet_receipt"] = v["dispatch_id"]
            ledger.save_artifacts(
                s,
                "packet_prepared" if pilot_tool else "prompt_prepared",
                (
                    Artifact(
                        meta["path"],
                        "packet",
                        document.content,
                        node_id,
                        v["dispatch_id"],
                        document=document.packet,
                    ),
                ),
                node=node_id,
                session=session,
                dispatch_id=v["dispatch_id"],
            )
        materialize_packet(ledger.root, meta, document.content)
        return {
            "prompt": str(p),
            "session": session,
            "dispatch_id": v["dispatch_id"],
            **commands,
        }


@dataclass(frozen=True)
class TransportAttempt:
    node_id: str
    operation: str
    expected_run: str
    expected_dispatch: str
    task_id: str
    session: str
    argv: list[str]
    effort_argv: list[str] | None
    out: Path
    err: Path


@dataclass(frozen=True)
class PersistentPrompt:
    session: AcpxSessionIdentity
    capabilities: WorkerTransportCapabilities
    parent: PacketRef | None
    dispatch: str
    socket: Path
    prompt: Path
    mcp: Path


def _persistent_directory(root: Path, session: str) -> Path:
    return Path("/tmp") / ("of-acp-" + graph_identity([str(root), session, os.geteuid()])[:24])


def _private_persistent_directory(directory: Path) -> None:
    info = directory.lstat()
    require(
        stat.S_ISDIR(info.st_mode) and info.st_uid == os.geteuid() and info.st_mode & 0o077 == 0,
        "Named ACP endpoint directory is not private",
    )


def _open_persistent_prompt(
    ledger: Ledger, node_id: str, state: State, lifetime: ExitStack
) -> PersistentPrompt:
    node, profile, _, session = assignment(state, node_id)
    _check_persistent_route(ledger, state, profile)
    attempt = state["nodes"][node_id]
    require(
        attempt["status"] == "running" and attempt.get("handle") == session,
        "Bind the observed ACP session before prompting",
    )
    config = state["config"]
    client = client_executable(config["acpx"]["command"], Path(config["_path"]).parent)
    version = subprocess.run(
        [client, "--version"],
        cwd=ledger.root,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        check=False,
        timeout=10,
        text=True,
    )
    require(
        version.returncode == 0 and version.stdout.strip() == "0.21.1",
        "Continuing ACPX requires qualified client version 0.21.1",
    )
    dispatch = attempt["dispatch_id"]
    shown = run_operation(ledger, node_id, "show", expected_dispatch=dispatch)
    require(shown["exit_code"] == 0 and not shown.get("stale"), "ACP session observation failed")
    raw = json.loads(Path(shown["stdout"]).read_bytes())
    current = AcpxSessionIdentity.from_show(raw)
    require(
        current is not None
        and (current.name, current.workspace, current.model)
        == (session, str(ledger.root), config["models"][profile["model"]]["id"]),
        "ACP session identity or model is unproved",
    )
    assert current is not None
    declared = raw.get("agentCapabilities")
    can_load = isinstance(declared, dict) and declared.get("loadSession") is True
    capabilities = WorkerTransportCapabilities(True, can_load, True, True)
    require(can_load, "Selected ACP backend did not advertise named-session load")
    parent = _persistent_parent(state, node_id, current)
    directory = _persistent_directory(ledger.root, session)
    directory.mkdir(mode=0o700, exist_ok=True)
    _private_persistent_directory(directory)
    socket = directory / "worker.sock"
    invocation = Path(lifetime.enter_context(tempfile.TemporaryDirectory(dir=directory)))
    prompt = invocation / "prompt.md"
    mcp = directory / "mcp.json"
    prompt.write_text(
        protected_packet_prompt(
            attempt,
            assignment=(state["run_id"], node["id"]),
            retained_context=parent is not None,
            questions=False,
        ),
        encoding="utf-8",
    )
    stable_config = {
        "mcpServers": [
            {
                "name": "factory",
                "command": sys.executable,
                "args": [
                    "-I",
                    str(Path(mcp_bridge).resolve()),
                    "--mcp-stdio",
                    str(socket),
                    node_id,
                    "--named-packet",
                ],
                "env": [],
            }
        ]
    }
    if mcp.exists() or mcp.is_symlink():
        info = mcp.lstat()
        require(
            stat.S_ISREG(info.st_mode)
            and info.st_uid == os.geteuid()
            and not info.st_mode & 0o077
            and read_json(mcp) == stable_config,
            "Named ACP tool binding changed; reconcile and replace the session",
        )
    else:
        atomic_json(mcp, stable_config)
    return PersistentPrompt(current, capabilities, parent, dispatch, socket, prompt, mcp)


def _freeze_persistent_packet(
    ledger: Ledger,
    node_id: str,
    persistent: PersistentPrompt,
    retained_ack: str | None,
) -> None:
    proof = None
    if persistent.parent is not None:
        if retained_ack is None:
            raise ContextNotRetained("Previous assignment receipt was not retained")
        proof = observe_continuity(
            ledger,
            node_id,
            persistent.parent,
            current=persistent.session,
            retained_ack=retained_ack,
            capabilities=persistent.capabilities,
        )
        if proof is None:
            raise ContextNotRetained("Previous assignment receipt does not match this ACP session")
    prepare_packet(ledger, node_id, continuity=proof, pilot_tool=True, runner="acpx")


def _prompt_receipt(
    ledger: Ledger, state: State, node_id: str, dispatch: str
) -> dict[str, Any] | None:
    record = accepted_prompt(state, dispatch)
    if record is None:
        return None
    if "acpx_session_sha256" in state["nodes"][node_id] and not packet_confirmed(
        state["nodes"][node_id]
    ):
        return None
    require(record.get("node") == node_id, "ACP prompt receipt belongs to a different node")
    session = state["nodes"][node_id].get("handle")
    require(session, "ACP prompt receipt has no bound session")
    stdout, stderr = record["stdout"], record["stderr"]
    return {
        "exit_code": 0,
        "stdout": str(storage_file(ledger.root, stdout)),
        "stderr": str(storage_file(ledger.root, stderr)),
        "run_id": state["run_id"],
        "dispatch_id": dispatch,
        "stdout_ref": stdout,
        "stderr_ref": stderr,
        "session": session,
        "gate": "NOT_EVALUATED",
        "replayed": True,
    }


def supervisor_prompt(attempt: Dispatch, canonical: bytes) -> str:
    """The canonical file remains evidence, while a protected worker gets its bootstrap."""
    if "packet_receipt" not in attempt:
        return canonical.decode("utf-8")
    require(
        sha256(canonical).hexdigest() == attempt.get("packet_file", {}).get("sha256"),
        "Protected ACP packet digest differs",
    )
    return protected_packet_prompt(attempt)


def _prepare_operation(
    ledger: Ledger,
    node_id: str,
    operation: str,
    lifetime: ExitStack,
    requested_dispatch: str | None,
    *,
    protected_transport: bool,
    persistent: PersistentPrompt | None = None,
) -> TransportAttempt | dict[str, Any]:
    with ledger.locked():
        s = ledger.read()
        v = s["nodes"][node_id]
        expected_run, expected_dispatch = s["run_id"], v["dispatch_id"]
        require(
            requested_dispatch is None or requested_dispatch == expected_dispatch,
            "Stale ACP operation",
        )
        if operation == "prompt" and requested_dispatch and v.get("prompt_submitted"):
            if receipt := _prompt_receipt(ledger, s, node_id, expected_dispatch):
                return receipt
        if operation in {"create", "prompt"}:
            check_config(s)
        n, profile, conn, session = assignment(s, node_id)
        if operation in {"create", "prompt"}:
            _check_dispatch_workspace(ledger, s, conn)
            if conn.get("continuing_session"):
                _check_persistent_route(ledger, s, profile)
        require(
            v["status"] in {"reserved", "running", "unknown", "done", "blocked"},
            "Node not dispatched",
        )
        config_dir = Path(s["config"]["_path"]).parent
        executable_path = client_executable(s["config"]["acpx"]["command"], config_dir)
        registry = read_json(ledger.root / ".acpxrc.json")
        directory = connection_directory(config_dir, ledger.root)
        expected_argv = [executable(conn["command"], directory), *conn.get("args", [])]
        require(
            registry.get("agents", {}).get(profile["connection"]) == {"argv": expected_argv},
            "ACP registry drift; run setup/reconcile",
        )
        prompt_path = None
        if operation == "create":
            require(v["status"] == "reserved", "Create requires reservation")
            RunSessions(s).request_acp_creation(agent_key(n))
        if operation == "prompt":
            require(
                not v.get("prompt_submitted"),
                "Prompt already submitted; never resend an uncertain turn",
            )
            require(
                v["status"] == "running", "Confirm session/model with workflow bind before prompt"
            )
            require(
                "packet_receipt" not in v or protected_transport or persistent is not None,
                "Protected packet requires the qualified ACP worker transport",
            )
            ledger.packet_dispatch(s, node_id, runner="acpx")
            if persistent is None:
                require(
                    not conn.get("continuing_session"), "Continuing ACPX needs its named transport"
                )
                meta = v.get("packet_file")
                if meta is None:
                    raise Invalid("Prepare the assignment before sending a prompt")
                document = read_packet_document(
                    ledger.root, s, n, meta, meta, packets=ledger.packets, history=ledger.history
                )
                materialize_packet(ledger.root, meta, document.content)
                prompt_path = storage_file(ledger.root, meta["path"])
            else:
                require(
                    persistent.dispatch == expected_dispatch
                    and "packet_file" not in v
                    and conn.get("continuing_session") is True,
                    "Protected ACP assignment changed before launch",
                )
                v["packet_receipt"] = expected_dispatch
                v["acpx_session_sha256"] = persistent.session.fingerprint()
                prompt_path = persistent.prompt
            bound = s["sessions"].get(agent_key(n))
            require(
                bound is not None and bound["handle"] == session,
                "Bound handle must equal prepared ACP session name",
            )
            if s.get("isolated_workers"):
                require_worker_confirmation(
                    s["run_id"],
                    v["dispatch_id"],
                    node_id,
                    session,
                    s.get("epochs", {}).get(agent_key(n), 0),
                )
            v["prompt_submitted"] = True
        argv = build_command(s, node_id, operation, prompt_path, verified_client=executable_path)
        if persistent is not None:
            argv[1:1] = ["--mcp-config", str(persistent.mcp), "--prompt-retries", "0"]
        effort_argv = None
        if operation == "prompt" and s["config"]["models"][profile["model"]].get("effort"):
            effort_argv = build_command(s, node_id, "set-effort", verified_client=executable_path)
            if persistent is not None:
                effort_argv[1:1] = ["--mcp-config", str(persistent.mcp)]
        prefix = f".factory/memory/state/{s['run_id']}-{v['dispatch_id']}-{operation}-{uuid4().hex}"
        stdout, stderr = prefix + ".stdout", prefix + ".stderr"
        out, err = storage_file(ledger.root, stdout), storage_file(ledger.root, stderr)
        s.setdefault("transport_artifacts", []).extend((stdout, stderr))
        ledger.save(
            s,
            "transport_requested",
            node=node_id,
            operation=operation,
            session=session,
            dispatch_id=expected_dispatch,
            argv=argv,
            stdout=stdout,
            stderr=stderr,
            **(
                {"operation_key": graph_identity([expected_run, expected_dispatch, operation])}
                if runtime_fingerprint(s) or "packet_receipt" in v
                else {}
            ),
            **({"effort_argv": effort_argv} if effort_argv else {}),
        )
        lease = storage_file(ledger.root, stdout + ".lock")
        lifetime.callback(lease.unlink, missing_ok=True)
        lifetime.enter_context(lock(lease))
    return TransportAttempt(
        node_id,
        operation,
        expected_run,
        expected_dispatch,
        n["task"],
        session,
        argv,
        effort_argv,
        out,
        err,
    )


def _execute_operation(
    ledger: Ledger,
    attempt_context: TransportAttempt,
    run: TransportRunner,
) -> TransportResult:
    argv, effort_argv = attempt_context.argv, attempt_context.effort_argv
    out, err = attempt_context.out, attempt_context.err
    try:
        with out.open("x", encoding="utf-8") as stdout, err.open("x", encoding="utf-8") as stderr:
            transport_streams.protect_writer(stdout)
            transport_streams.protect_writer(stderr)
            result = (
                run(effort_argv, cwd=ledger.root, stdout=stdout, stderr=stderr, check=False)
                if effort_argv
                else None
            )
            if result is None or result.returncode == 0:
                result = run(argv, cwd=ledger.root, stdout=stdout, stderr=stderr, check=False)
    except BaseException:
        _record_outcome(ledger, attempt_context, None)
        raise
    return result


def _record_outcome(ledger: Ledger, transport: TransportAttempt, exit_code: int | None) -> bool:
    """Persist any output under its original dispatch, including late and interrupted calls."""
    node, operation = transport.node_id, transport.operation
    with ledger.locked(wait=True):
        state = ledger.read()
        require(state["run_id"] == transport.expected_run, "Transport run changed")
        attempt = state["nodes"].get(node)
        expected_phase = {"create": "reserved", "prompt": "running"}.get(operation)
        current = (
            attempt is not None
            and attempt.get("dispatch_id") == transport.expected_dispatch
            and (expected_phase is None or attempt["status"] in {expected_phase, "unknown"})
        )
        if current and attempt is not None:
            if operation == "create" and exit_code == 0:
                RunSessions(state).confirm_acp_creation(transport.session)
            if operation in {"create", "prompt"} and exit_code != 0:
                attempt["status"] = advance(attempt, "lost")
            if (
                operation == "prompt"
                and exit_code == 0
                and "acpx_session_sha256" in attempt
                and not packet_confirmed(attempt)
            ):
                attempt["status"] = "unknown"
                attempt["reason"] = "Named ACP worker did not acknowledge the assignment packet"
        streams = {
            kind: f".factory/memory/state/{path.name}"
            for kind, path in (("stdout", transport.out), ("stderr", transport.err))
        }
        for name in streams.values():
            transport_streams.require_idle(storage_file(ledger.root, name))
        evidence = tuple(
            Artifact(name, kind, source, node, transport.expected_dispatch)
            for kind, name in streams.items()
            if (source := storage_file(ledger.root, name)).is_file()
        )
        ledger.save_artifacts(
            state,
            "transport_interrupted" if exit_code is None else "transport_returned",
            evidence,
            node=node,
            dispatch_id=transport.expected_dispatch,
            operation=operation,
            session=transport.session,
            **({"exit_code": exit_code} if exit_code is not None else {}),
            **({"status": "stale"} if not current else {}),
            **streams,
        )
    return current


def _reconcile_operation(
    ledger: Ledger, attempt_context: TransportAttempt, result: TransportResult
) -> dict[str, Any]:
    current = _record_outcome(ledger, attempt_context, result.returncode)
    session, out, err = attempt_context.session, attempt_context.out, attempt_context.err
    # Zero exit is transport only. Parent validates effective model, role output and evidence.
    return {
        "exit_code": result.returncode,
        "stdout": str(out),
        "stderr": str(err),
        "run_id": attempt_context.expected_run,
        "dispatch_id": attempt_context.expected_dispatch,
        "stdout_ref": f".factory/memory/state/{out.name}",
        "stderr_ref": f".factory/memory/state/{err.name}",
        **({"session": session} if current else {"stale": True}),
        **(
            {
                "tool": "ACPX",
                "reason": transport_streams.failure_reason(out, err, result.returncode),
            }
            if result.returncode
            else {}
        ),
        "gate": "NOT_EVALUATED",
    }


def run_operation(
    ledger: Ledger,
    node_id: str,
    operation: str,
    *,
    run: TransportRunner | None = None,
    expected_dispatch: str | None = None,
    protected_transport: bool = False,
) -> dict[str, Any]:
    # Journal before transport, then reconcile only the same dispatch.
    with runtime_use(ledger.root, "acpx"), ExitStack() as lifetime:
        persistent = None
        if operation == "prompt" and run is None:
            state = ledger.read()
            attempt_state = state["nodes"][node_id]
            require(
                expected_dispatch is None or attempt_state.get("dispatch_id") == expected_dispatch,
                "Stale ACP operation",
            )
            if uses_continuing_session(state, node_id) and not attempt_state.get(
                "prompt_submitted"
            ):
                persistent = _open_persistent_prompt(ledger, node_id, state, lifetime)
        with mutation(ledger.root) if operation in {"create", "prompt"} else nullcontext():
            attempt = _prepare_operation(
                ledger,
                node_id,
                operation,
                lifetime,
                expected_dispatch,
                protected_transport=protected_transport and run is not None,
                persistent=persistent,
            )
        if isinstance(attempt, dict):
            return attempt
        if persistent is not None:
            from factory.runtime.implement_runtime import _attempt_address, worker_report_ingress

            current = persistent
            ingress = worker_report_ingress(
                ledger,
                _attempt_address(ledger, node_id),
                current.socket,
                worker_uid=os.geteuid(),
                worker_gid=os.getegid(),
                local=True,
                packet_offer=lambda ack: _freeze_persistent_packet(ledger, node_id, current, ack),
            )
            try:
                lifetime.enter_context(ingress)
            except OSError, ValueError:
                _record_outcome(ledger, attempt, None)
                raise
        result = _execute_operation(ledger, attempt, subprocess.run if run is None else run)
        outcome = _reconcile_operation(ledger, attempt, result)
        if persistent is not None:
            current_state = ledger.read()["nodes"][node_id]
            acknowledged = current_state.get(
                "dispatch_id"
            ) == persistent.dispatch and packet_confirmed(current_state)
            outcome["packet_delivery"] = "acknowledged" if acknowledged else "unconfirmed"
        elif (
            operation == "close"
            and result.returncode == 0
            and uses_continuing_session(ledger.read(), node_id)
        ):
            directory = _persistent_directory(ledger.root, attempt.session)
            if directory.exists():
                _private_persistent_directory(directory)
                mcp = directory / "mcp.json"
                if set(directory.iterdir()) == {mcp}:
                    mcp.unlink()
                    directory.rmdir()
        return outcome


def reconcile_pilot_prompt(
    ledger: Ledger, node_id: str, response: object, *, effort_response: object = None
) -> bool:
    """Restore a durable supervisor result without resending its prompt."""
    from dataclasses import asdict

    from factory.runtime.implement_runtime import _attempt_address

    with mutation(ledger.root):
        with ledger.locked():
            state = ledger.read()
            address = _attempt_address(ledger, node_id)
            request = prompt_request(state, address.dispatch_id)
            if request is None:
                return False
            require(
                isinstance(response, dict)
                and response.get("attempt") == asdict(address)
                and response.get("step") == "prompt"
                and type(response.get("exit_code")) is int
                and isinstance(response.get("stdout"), str)
                and isinstance(response.get("stderr"), str),
                "Supervisor prompt result differs from the attempt",
            )
            assert isinstance(response, dict)
            argv = request["argv"]
            require(len(argv) >= 2 and argv[-2] == "--file", "Prompt request lacks its packet")
            packet = Path(argv[-1])
            attempt = state["nodes"][node_id]
            require(
                packet.is_absolute()
                and not packet.is_symlink()
                and packet.resolve().is_relative_to(
                    storage_directory(ledger.root, ".factory/memory")
                )
                and sha256(
                    supervisor_prompt(attempt, packet.read_bytes()).encode("utf-8")
                ).hexdigest()
                == response.get("prompt_sha256"),
                "Supervisor prompt packet differs",
            )
            require(
                attempt.get("prompt_submitted")
                and request.get("node") == node_id
                and request.get("session") == address.handle
                and request.get("operation_key") == address.operation_key,
                "Pilot prompt request differs from the attempt",
            )
            complete = {kind: response[kind].encode("utf-8") for kind in ("stdout", "stderr")}
            if request.get("effort_argv"):
                require(
                    isinstance(effort_response, dict)
                    and effort_response.get("attempt") == asdict(address)
                    and effort_response.get("step") == "set-effort"
                    and isinstance(effort_response.get("group_identity"), str)
                    and effort_response["group_identity"] == response.get("group_identity")
                    and effort_response.get("prompt_sha256") is None
                    and type(effort_response.get("exit_code")) is int
                    and effort_response["exit_code"] == 0
                    and isinstance(effort_response.get("stdout"), str)
                    and isinstance(effort_response.get("stderr"), str),
                    "Supervisor effort result differs from the prompt attempt",
                )
                assert isinstance(effort_response, dict)
                # The normal adapter writes set-effort before prompt to the same streams.
                complete = {
                    kind: effort_response[kind].encode("utf-8") + data
                    for kind, data in complete.items()
                }
            else:
                require(
                    effort_response is None, "Prompt request did not specify an effort operation"
                )
            if returned := recorded_prompt_return(state, request):
                references = {
                    "stdout": returned.get("recovered_stdout", request["stdout"]),
                    "stderr": returned.get("recovered_stderr", request["stderr"]),
                }
                require(
                    returned.get("exit_code") == response["exit_code"]
                    and all(
                        ledger.history.stored_evidence(
                            ledger.root, address.run_id, name, allow_loose=False
                        )
                        == complete[kind]
                        for kind, name in references.items()
                    ),
                    "Supervisor prompt result conflicts with the recorded return",
                )
                return True
            require(attempt["status"] in {"running", "unknown"}, "Pilot prompt attempt is inactive")
            evidence = []
            recovered = {}
            for kind, name in (("stdout", request["stdout"]), ("stderr", request["stderr"])):
                path = storage_file(ledger.root, name)
                require(not path.is_symlink(), "Invalid pilot transport output")
                transport_streams.require_idle(path)
                previous = ledger.history.stored_evidence(
                    ledger.root, address.run_id, name, allow_loose=True
                )
                if path.exists():
                    captured = path.read_bytes()
                    require(
                        previous is None or previous == captured, "Pilot transport capture changed"
                    )
                    if previous is None:
                        previous = captured
                        evidence.append(
                            Artifact(name, kind, previous, node_id, address.dispatch_id)
                        )
                require(
                    previous is None or complete[kind].startswith(previous),
                    "Pilot transport output conflicts",
                )
                recovered_name = name + ".recovered"
                evidence.append(
                    Artifact(recovered_name, kind, complete[kind], node_id, address.dispatch_id)
                )
                recovered[f"recovered_{kind}"] = recovered_name
            exit_code = response["exit_code"]
            if exit_code != 0:
                attempt["status"] = advance(attempt, "lost")
            ledger.save_artifacts(
                state,
                "transport_returned",
                tuple(evidence),
                node=node_id,
                dispatch_id=address.dispatch_id,
                operation="prompt",
                operation_key=address.operation_key,
                session=address.handle,
                exit_code=exit_code,
                stdout=request["stdout"],
                stderr=request["stderr"],
                **recovered,
            )
            return True


class DoctorConfig(TypedDict):
    _path: str
    acpx: NotRequired[Acpx]


def doctor(config: DoctorConfig, connection: str | None = None) -> dict[str, Any]:
    """Resolve exactly as dispatch does; report each unavailable executable."""
    base = Path(config["_path"]).parent
    connections = config["acpx"]["connections"]
    if not (connection is None or connection in connections):
        raise ValueError("Unknown ACP connection")
    if connection is not None:
        connections = {connection: connections[connection]}
    errors = {}

    def resolve(key: str, command: str, *, client: bool = False) -> str | None:
        try:
            if client:
                return client_executable(command, base)
            return executable(command, connection_directory(base))
        except (Invalid, OSError) as exc:
            errors[key] = str(exc)
            return None

    result: dict[str, object] = {
        "acpx": resolve("acpx", config["acpx"]["command"], client=True),
        "connections": {key: resolve(key, value["command"]) for key, value in connections.items()},
        "live_handshake": "NOT_RUN",
    }
    result["errors"] = errors
    return result


def build_parser(
    parser: argparse.ArgumentParser | None = None,
) -> argparse.ArgumentParser:
    p = parser or argparse.ArgumentParser(description=__doc__)
    p.add_argument("--workspace", default=".")
    p.add_argument("--config", default=str(FACTORY_ROOT / "factory.yaml"))
    sub = p.add_subparsers(dest="action", required=True)
    sub.add_parser("doctor").add_argument(
        "--connection", help="Check only this connection and the acpx client"
    )
    setup = sub.add_parser("setup", help="Register the configured ACP connection in this checkout")
    setup.add_argument("connection")
    setup.add_argument(
        "--dry-run", action="store_true", help="Show the proposed local registry change"
    )
    sub.add_parser("prepare").add_argument("node")
    r = sub.add_parser("run")
    r.add_argument("node")
    r.add_argument("--dispatch", required=True)
    r.add_argument("operation", choices=["create", "show", "status", "prompt", "cancel", "close"])
    return p


def run(args: argparse.Namespace, p: argparse.ArgumentParser) -> int:
    as_json = getattr(args, "json", False)
    if args.action == "setup" and args.dry_run:
        try:
            preview = install_connection(
                load_config(args.config),
                Path(args.workspace).resolve(),
                args.connection,
                dry_run=True,
            )
        except (Invalid, KeyError, OSError, ValueError) as exc:
            if as_json:
                raise
            p.exit(1, f"BLOCKED: {exc}\n")
        print(json.dumps(preview, ensure_ascii=False, indent=2))
        return 0
    handler = initialize(args.workspace, "acp_" + args.action)
    failed = False
    ledger = Ledger(args.workspace)
    try:
        if args.action == "doctor":
            c = load_config(args.config)
            result = doctor(c, args.connection)
        elif args.action == "setup":
            result = install_connection(load_config(args.config), ledger.root, args.connection)
        elif args.action == "prepare":
            result = prepare_prompt(ledger, args.node)
        else:
            result = run_operation(
                ledger, args.node, args.operation, expected_dispatch=args.dispatch
            )
        if args.action == "doctor" and result["errors"]:
            failed = True
            event("operation_failed", error_code="executable_unavailable")
            if as_json:
                details = result["errors"]
                message = "Unavailable ACP executables for " + ", ".join(details)
                if bound_project_locations() is not None:
                    message += ". " + ". ".join(f"{key}: {value}" for key, value in details.items())
                emit_error("executable_unavailable", message)
            else:
                print(json.dumps(result, ensure_ascii=False, indent=2))
            return 1
        print(json.dumps(result, ensure_ascii=False, indent=2))
        if args.action in {"setup", "doctor"}:
            event("operation_completed")
        if args.action == "run" and (exit_code := result["exit_code"]):
            failed = True
            return int(exit_code if exit_code > 0 else 128 - exit_code)
        if args.action == "run" and result.get("packet_delivery") == "unconfirmed":
            failed = True
            return 1
        return 0
    except BaseException as exc:
        failed = True
        event(
            "operation_failed",
            error_code=error_code(exc),
            **(
                ledger.failure_context(getattr(args, "node", None))
                if args.action not in {"doctor", "setup", "run"}
                else {}
            ),
        )
        if not as_json and isinstance(exc, (Invalid, KeyError, OSError, ValueError)):
            p.exit(1, f"BLOCKED: {exc}\n")
        raise
    finally:
        finish(handler, failed=failed)


def main() -> int:
    p = build_parser()
    return run(p.parse_args(), p)


if __name__ == "__main__":
    sys.exit(main())
