#!/usr/bin/env python3
"""ACP transport helper. Reservation and acceptance belong to the workflow ledger."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess

# Direct CLI execution and import-by-path use the same tool modules.
import sys
from contextlib import ExitStack, nullcontext
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Any, Literal, NotRequired, Protocol, TypedDict
from uuid import uuid4

from factory.cli_output import emit_error
from factory.diagnostics.events import event
from factory.diagnostics.records import error_code
from factory.integrations.acpx import CLIENT_COMMAND, CLIENT_DIRECTORY, client_executable
from factory.integrations.contracts import IntegrationError
from factory.isolated_runs.binding import mutation
from factory.logging_config import finish, initialize
from factory.paths import FACTORY_ROOT
from factory.runtime.contracts import (
    Acpx,
    Config,
    Connection,
    Node,
    Profile,
    State,
    agent_key,
)
from factory.runtime.history.artifact_ref import Artifact
from factory.runtime.packets.content import freeze_packet, materialize_packet, read_packet_document
from factory.runtime.scheduling.attempt_graph import advance
from factory.runtime.scheduling.run_sessions import RunSessions
from factory.runtime.transport import streams as transport_streams
from factory.runtime.transport.evidence import accepted_prompt
from factory.runtime.workflow import Ledger
from factory.runtime.workflow_config import (
    check_capabilities,
    check_config,
    load_config,
)
from factory.runtime.workflow_core import (
    Invalid,
    atomic_json,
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


def executable(command: str, config_dir: str | Path) -> str:
    if command == CLIENT_COMMAND:
        try:
            return str(client_executable(Path(config_dir).absolute() / CLIENT_DIRECTORY))
        except IntegrationError as exc:
            raise Invalid(str(exc)) from None
    if "/" in command or "\\" in command:
        p = Path(command).expanduser()
        p = p if p.is_absolute() else Path(config_dir) / p
        require(p.is_file() and os.access(p, os.X_OK), f"Executable unavailable: {p}")
        return str(p.resolve())
    found = shutil.which(command)
    if found is None:
        raise Invalid(f"Executable unavailable on PATH: {command}")
    return found


def install_connection(
    config: Config, workspace: str | Path, alias: str, *, dry_run: bool = False
) -> dict[str, Any]:
    """Explicit setup only. Preserve unrelated configuration; reject conflicts."""
    conn = config["acpx"]["connections"][alias]
    argv = [executable(conn["command"], Path(config["_path"]).parent), *conn.get("args", [])]
    root = Path(workspace)
    target = root / ".acpxrc.json"
    guard = (
        nullcontext() if dry_run else lock(relative(root, ".factory/memory/state/acpx-setup.lock"))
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
    state: State, node_id: str, operation: str, prompt: str | Path | None = None
) -> list[str]:
    node, profile, conn, session = assignment(state, node_id)
    c = state["config"]
    if operation in {"create", "prompt"}:
        check_capabilities(profile, node)
    model = c["models"][profile["model"]]
    effort = model.get("effort")
    require(
        not effort or profile["harness"] == "opencode",
        "ACP effort needs a confirmed backend-specific mapping; not silently ignored",
    )
    command = c["acpx"]["command"]
    if command == CLIENT_COMMAND:
        command = executable(command, Path(c["_path"]).parent)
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
        return base + ["set", "effort", str(effort), "-s", session]
    return base + tails[operation]


def prepare_prompt(ledger: Ledger, node_id: str) -> dict[str, Any]:
    with ledger.locked():
        s = ledger.read()
        n, v = ledger.packet_dispatch(s, node_id, runner="acpx")
        _, _, conn, session = assignment(s, node_id)
        _check_dispatch_workspace(ledger, s, conn)
        require(not v.get("prompt_submitted"), "Prompt already submitted")
        meta, document = freeze_packet(
            ledger.root, s, n, v, packets=ledger.packets, history=ledger.history
        )
        p = ledger.root / meta["path"]
        commands = {
            "create": build_command(s, node_id, "create"),
            "show": build_command(s, node_id, "show"),
            "prompt_argv": build_command(s, node_id, "prompt", p),
        }
        ledger.save_artifacts(
            s,
            "prompt_prepared",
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


def _prompt_receipt(
    ledger: Ledger, state: State, node_id: str, dispatch: str
) -> dict[str, Any] | None:
    record = accepted_prompt(state, dispatch)
    if record is None:
        return None
    require(record.get("node") == node_id, "ACP prompt receipt belongs to a different node")
    session = state["nodes"][node_id].get("handle")
    require(session, "ACP prompt receipt has no bound session")
    stdout, stderr = record["stdout"], record["stderr"]
    return {
        "exit_code": 0,
        "stdout": str(relative(ledger.root, stdout)),
        "stderr": str(relative(ledger.root, stderr)),
        "run_id": state["run_id"],
        "dispatch_id": dispatch,
        "stdout_ref": stdout,
        "stderr_ref": stderr,
        "session": session,
        "gate": "NOT_EVALUATED",
        "replayed": True,
    }


def _prepare_operation(
    ledger: Ledger,
    node_id: str,
    operation: str,
    lifetime: ExitStack,
    requested_dispatch: str | None,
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
        require(
            v["status"] in {"reserved", "running", "unknown", "done", "blocked"},
            "Node not dispatched",
        )
        config_dir = Path(s["config"]["_path"]).parent
        executable_path = executable(s["config"]["acpx"]["command"], config_dir)
        registry = read_json(ledger.root / ".acpxrc.json")
        expected_argv = [executable(conn["command"], config_dir), *conn.get("args", [])]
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
                v["status"] == "running", "Confirm session/model with workflow bind before prompt"
            )
            require(
                not v.get("prompt_submitted"),
                "Prompt already submitted; never resend an uncertain turn",
            )
            ledger.packet_dispatch(s, node_id, runner="acpx")
            meta = v.get("packet_file")
            if meta is None:
                raise Invalid("Prepare the assignment before sending a prompt")
            document = read_packet_document(
                ledger.root, s, n, meta, meta, packets=ledger.packets, history=ledger.history
            )
            materialize_packet(ledger.root, meta, document.content)
            prompt_path = ledger.root / meta["path"]
            bound = s["sessions"].get(agent_key(n))
            require(
                bound is not None and bound["handle"] == session,
                "Bound handle must equal prepared ACP session name",
            )
            v["prompt_submitted"] = True
        argv = build_command(s, node_id, operation, prompt_path)
        argv[0] = executable_path
        effort_argv = None
        if operation == "prompt" and s["config"]["models"][profile["model"]].get("effort"):
            effort_argv = build_command(s, node_id, "set-effort")
            effort_argv[0] = executable_path
        prefix = ledger.dir / f"{s['run_id']}-{v['dispatch_id']}-{operation}-{uuid4().hex}"
        out, err = Path(str(prefix) + ".stdout"), Path(str(prefix) + ".stderr")
        for p in (out, err):
            require(not p.is_symlink(), "Symlink transport output")
            s.setdefault("transport_artifacts", []).append(p.relative_to(ledger.root).as_posix())
        ledger.save(
            s,
            "transport_requested",
            node=node_id,
            operation=operation,
            session=session,
            dispatch_id=expected_dispatch,
            argv=argv,
            stdout=out.relative_to(ledger.root).as_posix(),
            stderr=err.relative_to(ledger.root).as_posix(),
            **({"effort_argv": effort_argv} if effort_argv else {}),
        )
        lease = relative(ledger.root, out.relative_to(ledger.root).as_posix() + ".lock")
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
        streams = {
            kind: path.relative_to(ledger.root).as_posix()
            for kind, path in (("stdout", transport.out), ("stderr", transport.err))
        }
        for name in streams.values():
            transport_streams.require_idle(relative(ledger.root, name))
        evidence = tuple(
            Artifact(name, kind, source, node, transport.expected_dispatch)
            for kind, name in streams.items()
            if (source := relative(ledger.root, name)).is_file()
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
        "stdout_ref": out.relative_to(ledger.root).as_posix(),
        "stderr_ref": err.relative_to(ledger.root).as_posix(),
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
) -> dict[str, Any]:
    # Journal before transport, then reconcile only the same dispatch.
    with ExitStack() as lifetime:
        with mutation(ledger.root) if operation in {"create", "prompt"} else nullcontext():
            attempt = _prepare_operation(ledger, node_id, operation, lifetime, expected_dispatch)
        if isinstance(attempt, dict):
            return attempt
        result = _execute_operation(ledger, attempt, subprocess.run if run is None else run)
        return _reconcile_operation(ledger, attempt, result)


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

    def resolve(key: str, command: str) -> str | None:
        try:
            return executable(command, base)
        except (Invalid, OSError) as exc:
            errors[key] = str(exc)
            return None

    result: dict[str, object] = {
        "acpx": resolve("acpx", config["acpx"]["command"]),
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
                emit_error(
                    "executable_unavailable",
                    "Unavailable ACP executables for " + ", ".join(result["errors"]),
                )
            else:
                print(json.dumps(result, ensure_ascii=False, indent=2))
            return 1
        print(json.dumps(result, ensure_ascii=False, indent=2))
        if args.action in {"setup", "doctor"}:
            event("operation_completed")
        if args.action == "run" and (exit_code := result["exit_code"]):
            failed = True
            return int(exit_code if exit_code > 0 else 128 - exit_code)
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
