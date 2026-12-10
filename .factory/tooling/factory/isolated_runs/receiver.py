"""Run and observe the detached Implement coordinator inside its own environment."""

import argparse
import json
import math
import os
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import uuid
from contextlib import closing
from pathlib import Path
from typing import Literal

from pydantic import Field, TypeAdapter, ValidationError

from factory.database.provider import current_database
from factory.database.sqlite.review_db import DATABASE as REVIEW_DATABASE
from factory.database.sqlite.workflow_db import DATABASE, read_only
from factory.environment import settings, use_environment
from factory.isolated_runs import worktree
from factory.isolated_runs.binding import (
    CONTROL,
    Binding,
    Lease,
    control_directory,
    read_answer,
    read_binding,
)
from factory.isolated_runs.contracts import (
    Answer,
    JournalStatus,
    NodeStatus,
    Question,
    Record,
    Result,
    RunID,
)
from factory.isolated_runs.project import overlay_digest
from factory.ocr import resolve_ocr
from factory.project.contracts import ProjectData
from factory.project.profile_io import parse_yaml
from factory.project.profile_rules import project_checks
from factory.runtime import command_worker
from factory.runtime.contracts import Config, State
from factory.runtime.final_review import settings as final_review_settings
from factory.runtime.scheduling import lifecycle_graph
from factory.runtime.scheduling.orchestrator_graph import assignment_ticket
from factory.runtime.transport.streams import ProviderPause, current_provider_pause_observation
from factory.runtime.workflow import Ledger
from factory.runtime.workflow_config import load_config, validate_settings
from factory.runtime.workflow_core import atomic_json, digest, lock, relative, require

_PROGRESS_EVENTS = {
    "accepted",
    "archived",
    "bound",
    "check_finished",
    "check_process",
    "check_returned",
    "correction_decided",
    "created",
    "finished",
    "isolated_answer",
    "isolated_question",
    "packet_confirmed",
    "report_submitted",
    "reserved",
}
_ROUTE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,95}")
_PRIVATE_PREFIXES = ("sk-", "sk_", "ghp_", "github_pat_", "xoxb-", "xoxp-")
_RECEIPT_ID = re.compile(r"[a-f0-9]{32}")
_EXECUTION_ID = re.compile(r"[a-f0-9]{64}")
_UTC_LIMIT = 253402300800.0


class StartReceipt(Record):
    run_id: RunID
    resource_id: str
    start_attempt_id: str


class CommandProgress(Record):
    execution_id: str
    stage: str
    remaining_seconds: float | None = None
    overdue: bool | None = None


class RoleRoute(Record):
    dispatch_id: str
    role: str | None = None
    profile: str | None = None
    requested_model: str | None = None
    requested_provider: str | None = None
    requested_runner: Literal["native", "acpx"] | None = None
    requested_connection: str | None = None
    confirmed_model: str | None = None
    confirmed_provider: str | None = None
    confirmed_runner: Literal["native", "acpx"] | None = None
    confirmed_connection: str | None = None
    provider_pause: ProviderPause | None = None
    provider_pause_ended: bool = False


class Observation(Record):
    process: str
    journal: str | None = None
    result: Result | None = None
    question: Question | None = None
    first_worker_at: float | None = None
    journal_status: JournalStatus | None = None
    unresolved_nodes: list[str] = Field(default_factory=list)
    obsolete_workers: list[str] = Field(default_factory=list)
    settled_workers: list[str] = Field(default_factory=list)
    coordinator_process: str = "unstarted"
    start_receipt: StartReceipt | None = None
    worker_requests: list[Lease] = Field(default_factory=list)
    last_event: str | None = None
    last_progress_at: float | None = None
    active_commands: list[CommandProgress] = Field(default_factory=list)
    role_routes: list[RoleRoute] = Field(default_factory=list)


class Process(Record):
    pid: int
    started: str


def _journal(root: Path, binding: Binding) -> State | None:
    ledger = Ledger(root)
    with read_only():
        try:
            journal = ledger.read()
        except FileNotFoundError:
            try:
                journal = ledger.history.archived_state(ledger.root, binding.run_id)
            except FileNotFoundError:
                return None
    require(journal["run_id"] == binding.run_id, "Journal does not belong to the isolated run")
    return journal


def _result(state: State) -> Result | None:
    if state["status"] == "active":
        return None
    reason = state.get("summary", "Implement closed")
    if state["status"] == "completed":
        accepted = state.get("isolated_accepted_sha")
        require(accepted, "Completed isolated Implement lacks an accepted SHA")
        return Result(outcome="completed", reason=reason, accepted_sha=accepted)
    if "isolated_failure" in state:
        return Result(outcome="failed", reason=state["isolated_failure"])
    return Result(outcome="cancelled", reason=reason)


def _process(directory: Path, name: str) -> Process | None:
    file = directory / f"{name}.pid"
    return Process.model_validate_json(file.read_bytes()) if file.is_file() else None


def _started(pid: int) -> str | None:
    if Path("/proc/self/stat").is_file():
        try:
            stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
        fields = stat.rsplit(")", 1)[1].split()
        return None if fields[0] in {"Z", "X"} else fields[19]
    identity = subprocess.run(
        ["/bin/ps", "-p", str(pid), "-o", "lstart="],
        capture_output=True,
        text=True,
        check=False,
    )
    return identity.stdout.strip() or None


def _capture_process(directory: Path, name: str, pid: int) -> None:
    started = _started(pid)
    require(started, f"Cannot establish {name} process identity")
    assert started is not None
    atomic_json(directory / f"{name}.pid", Process(pid=pid, started=started).model_dump())


def _alive(pid: int, *, group: bool = False) -> bool:
    try:
        if group:
            os.killpg(pid, 0)
        else:
            os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def _process_status(directory: Path, name: str) -> str:
    process = _process(directory, name)
    if process is None:
        return "unstarted"
    started = _started(process.pid)
    return "alive" if started == process.started else "unknown" if started else "exited"


def _start_receipt(directory: Path) -> StartReceipt | None:
    path = directory / "start-receipt.json"
    return StartReceipt.model_validate_json(path.read_bytes()) if path.is_file() else None


def _active_commands(root: Path, state: State) -> list[CommandProgress]:
    if state["status"] != "active":
        return []
    active = []
    for execution_id, receipt in sorted(Ledger.active_commands(state).items()):
        owner = receipt.get("owner")
        dispatch = state["nodes"].get(receipt["node_id"])
        if (
            not _EXECUTION_ID.fullmatch(execution_id)
            or owner is None
            or owner["execution_id"] != execution_id
            or receipt["run_id"] != state["run_id"]
            or "process_facts" in receipt
            or "ended_at" in receipt
            or dispatch is None
            or dispatch["status"] != "running"
            or dispatch.get("dispatch_id") != receipt["dispatch_id"]
        ):
            continue
        stage: str = "composite" if receipt.get("composite_stages") else receipt["spec"]["kind"]
        timing = command_worker.active_timing(root, execution_id, receipt)
        if timing is None or not math.isfinite(timing[1]) or _route_name(timing[0]) is None:
            active.append(CommandProgress(execution_id=execution_id, stage=stage))
        else:
            stage, remaining = timing
            active.append(
                CommandProgress(
                    execution_id=execution_id,
                    stage=stage,
                    remaining_seconds=remaining,
                    overdue=remaining < 0,
                )
            )
    return active


def _route_name(value: str | None) -> str | None:
    if value and _ROUTE_NAME.fullmatch(value) and not value.lower().startswith(_PRIVATE_PREFIXES):
        return value
    return None


def _model_id(value: str | None) -> str | None:
    if value and len(value) <= 96 and all(_route_name(part) for part in value.split("/")):
        return value
    return None


def _role_routes(root: Path, state: State) -> list[RoleRoute]:
    if state["status"] != "active":
        return []
    bound_models = {
        (event.get("node"), event.get("dispatch_id"), event.get("handle")): event.get("model")
        for event in state["events"]
        if event["event"] == "bound" and event.get("handle")
    }
    config = state["config"]
    routes = []
    for node_id, dispatch in sorted(state["nodes"].items()):
        dispatch_id = dispatch.get("dispatch_id", "")
        if dispatch["status"] not in {
            "reserved",
            "running",
            "unknown",
        } or not _RECEIPT_ID.fullmatch(dispatch_id):
            continue
        profile_id = dispatch.get("profile", "")
        profile = config["profiles"].get(profile_id)
        model = config["models"].get(profile["model"]) if profile else None
        runner = profile.get("runner") if profile else None
        provider_pause = None
        provider_pause_ended = False
        if profile and runner == "acpx" and profile.get("harness") == "opencode":
            evidence = current_provider_pause_observation(root, state, dispatch_id)
            provider_pause_ended = evidence.ended
            if (pause := evidence.pause) is not None:
                resume_after = pause["resume_after"]
                provider_pause = ProviderPause(
                    kind=pause["kind"],
                    resume_after=resume_after
                    if resume_after is not None and 0 <= resume_after < _UTC_LIMIT
                    else None,
                )
        routes.append(
            RoleRoute(
                dispatch_id=dispatch_id,
                role=_route_name(dispatch.get("role")),
                profile=_route_name(profile_id),
                requested_model=_model_id(model.get("id")) if model else None,
                requested_runner=runner,
                requested_connection=_route_name(profile.get("connection")) if profile else None,
                confirmed_model=_model_id(
                    bound_models.get((node_id, dispatch_id, dispatch.get("handle")))
                ),
                confirmed_runner="acpx" if provider_pause or provider_pause_ended else None,
                provider_pause=provider_pause,
                provider_pause_ended=provider_pause_ended,
            )
        )
    return routes


def observe(directory: Path) -> Observation:
    binding = read_binding(directory)
    root = Path(binding.workspace)
    process = _process_status(directory, "receiver")
    if (directory / "receiver.exited").is_file():
        process = "exited"
    observation = Observation(
        process=process,
        coordinator_process=_process_status(directory, "coordinator"),
        start_receipt=_start_receipt(directory),
        worker_requests=[
            Lease.model_validate_json(path.read_bytes())
            for path in sorted((directory / "leases").glob("*.request"))
            if not path.is_symlink()
        ]
        if binding.resource_id is not None
        else [],
    )
    state = _journal(root, binding)
    if state is None:
        return observation
    raw_question = state.get("isolated_question")
    first_worker_at = next(
        (event["at"] for event in state["events"] if event["event"] == "packet_confirmed"), None
    )
    progress = next(
        (
            event
            for event in reversed(state["events"])
            if event["event"] in _PROGRESS_EVENTS and 0 <= event["at"] < _UTC_LIMIT
        ),
        None,
    )
    with use_environment({**settings(), CONTROL: str(directory)}):
        active = _active_commands(root, state)
    return Observation(
        process=observation.process,
        coordinator_process=observation.coordinator_process,
        start_receipt=observation.start_receipt,
        worker_requests=observation.worker_requests,
        journal=DATABASE,
        result=_result(state),
        question=Question.model_validate(raw_question) if raw_question is not None else None,
        first_worker_at=first_worker_at,
        last_event=progress["event"] if progress else None,
        last_progress_at=progress["at"] if progress else None,
        active_commands=active,
        role_routes=_role_routes(root, state),
        journal_status=JournalStatus(
            revision=state["revision"],
            status=state["status"],
            nodes={
                node: NodeStatus(
                    status=attempt["status"],
                    attempt=attempt["attempt"],
                    dispatch_id=attempt.get("dispatch_id"),
                )
                for node, attempt in state["nodes"].items()
            },
            answers=state.get("isolated_answers", {}),
        ),
        unresolved_nodes=[
            node
            for node, attempt in state["nodes"].items()
            if attempt["status"] in {"blocked", "unknown"}
        ],
        obsolete_workers=obsolete_worker_requests(directory, state),
        settled_workers=[
            *settled_review_workers(directory, binding),
            *[
                event["dispatch_id"]
                for event in state["events"]
                if "dispatch_id" in event
                and (
                    event["event"] == "finished"
                    or event["event"] == "reconciled"
                    and event.get("status") == "blocked"
                )
            ],
        ],
    )


def obsolete_worker_requests(directory: Path, state: State) -> list[str]:
    valid = {
        attempt["dispatch_id"]
        for attempt in state["nodes"].values()
        if attempt["status"] in {"reserved", "running", "unknown"} and "dispatch_id" in attempt
    }
    valid.update(
        assignment_ticket(state["run_id"], state["revision"], node, attempt["attempt"] + 1)
        for node, attempt in state["nodes"].items()
        if attempt["status"] == "pending"
    )
    return [
        request.dispatch
        for file in (directory / "leases").glob("*.request")
        if (request := Lease.model_validate_json(file.read_bytes())).review_id is None
        and request.run_id == state["run_id"]
        and request.dispatch not in valid
    ]


def settled_review_workers(directory: Path, binding: Binding) -> list[str]:
    requests = [
        Lease.model_validate_json(path.read_bytes())
        for path in (directory / "leases").glob("*.request")
        if path.with_suffix(".granted").is_file()
    ]
    review_ids = {
        request.review_id
        for request in requests
        if request.run_id == binding.run_id and request.review_id is not None
    }
    processes = current_database().processes
    with use_environment({**settings(), CONTROL: str(directory)}):
        return [
            attempt.dispatch
            for review_id in sorted(review_ids)
            for attempts in processes.get(
                Path(binding.workspace), review_id
            ).state.attempts.values()
            for attempt in attempts
            if attempt.status in {"done", "failed"}
        ]


def ask(root: Path, text: str, *, final_failure: bool = False) -> Question:
    directory = control_directory()
    require(directory is not None, "Owner questions require a managed Implement")
    assert directory is not None
    require(text.strip(), "An owner question must not be blank")
    ledger = Ledger(root)
    with lock(directory / "receiver.lock", wait=True), ledger.locked():
        require(not (directory / "stop.json").exists(), "Stop was recorded for this run")
        binding = read_binding(directory)
        state = _journal(root, binding)
        require(state and state["status"] == "active", "Need the active Implement journal")
        assert state is not None
        purpose: Literal["choice", "final-failure"] = "final-failure" if final_failure else "choice"
        if previous := state.get("isolated_question"):
            require(
                previous["text"] == text and previous.get("purpose", "choice") == purpose,
                "A question is already open for this run",
            )
            return Question.model_validate(previous)
        require(
            all(
                attempt["status"] not in {"reserved", "running", "unknown"}
                for attempt in state["nodes"].values()
            ),
            "Resolve outstanding assignments before pausing for the owner",
        )
        opened_at = time.time()
        question = Question(
            id="question-" + uuid.uuid4().hex[:12], text=text, purpose=purpose, opened_at=opened_at
        )
        state["isolated_question"] = {
            "id": question.id,
            "text": question.text,
            "purpose": question.purpose,
            "opened_at": opened_at,
        }
        state["pause_reason"] = text
        ledger.save(state, "isolated_question", request_id=question.id, reason=text)
        return question


def _answer(directory: Path, binding: Binding, answer: Answer) -> bool:
    root = Path(binding.workspace)
    ledger = Ledger(root)
    with lock(directory / "receiver.lock", wait=True), ledger.locked():
        if (directory / "stop.json").exists():
            return False
        state = _journal(root, binding)
        if state is None or state["status"] != "active":
            return False
        question = state.get("isolated_question")
        if question is None or question["id"] != answer.question:
            return False
        if answer.authorize_failure:
            require(
                question.get("purpose") == "final-failure", "Question did not ask to close the run"
            )
            state.setdefault("isolated_failure_authorizations", []).append(answer.question)
        del state["isolated_question"]
        del state["pause_reason"]
        state.setdefault("isolated_answers", {})[answer.question] = answer.text
        ledger.save(state, "isolated_answer", request_id=answer.question)
        return True


def coordinator_command(config: Path) -> tuple[str, str]:
    settings = validate_settings(parse_yaml(config.read_text(encoding="utf-8")))
    orchestrator = settings.get("orchestrator")
    require(orchestrator is not None, "Set orchestrator.model for detached Implement")
    assert orchestrator is not None
    model = settings["models"].get(orchestrator["model"])
    require(model, "Unknown orchestrator model alias")
    assert model is not None
    adapter = settings["adapters"][model["adapter"]]
    require(
        adapter["runner"] == "native" and adapter["harness"] == "codex",
        "Detached Implement requires a supported coordinator adapter (codex)",
    )
    require(shutil.which("codex"), "Codex CLI is unavailable in the selected workspace")
    model_id = model["id"]
    require(model_id, "The coordinator must name a concrete model ID")
    assert model_id is not None
    return model_id, model.get("effort", "medium")


def _available_executable(command: str, cwd: Path) -> str | None:
    if os.path.dirname(command):
        return shutil.which(str(cwd / command))
    search_path = os.pathsep.join(str(cwd / entry) for entry in os.get_exec_path())
    return shutil.which(command, path=search_path)


def _project_test_executables(root: Path, policy: ProjectData) -> None:
    checks = project_checks(policy, all_processes=False)
    commands = {
        check["id"]: check["execution"] for check in checks if check["kind"] != "observation"
    }
    required = {
        stage
        for check in checks
        if check["kind"] == "tests"
        for stage in check["execution"].get("stages", [check["id"]])
    }
    for check_id in sorted(required):
        require(check_id in commands, f"Missing project test command for check {check_id}")
        execution = commands[check_id]
        cwd = root if execution["cwd"] == "." else relative(root, execution["cwd"])
        require(cwd.is_dir(), f"Project test working directory unavailable for check {check_id}")
        require(
            execution["argv"] and _available_executable(execution["argv"][0], cwd),
            f"Project test executable unavailable for check {check_id}",
        )


def _remote_worker_executables(config: Config, root: Path) -> None:
    defaults = set(config["_defaults"].values())
    profiles = [config["profiles"][profile_id] for profile_id in sorted(defaults)]
    for profile in profiles:
        if profile["runner"] == "native" and profile["harness"] != "codex":
            tool = profile["harness"]
            require(shutil.which(tool), f"Missing native worker executable: {tool}")
    if any(profile["runner"] == "acpx" for profile in profiles):
        from factory.adapters.acpx_adapter import executable
        from factory.integrations.acpx import CLIENT_COMMAND

        command = config["acpx"]["command"]
        if command == CLIENT_COMMAND:
            executable(command, Path(config["_path"]).parent)
        else:
            require(_available_executable(command, root), "ACP client executable unavailable")


def preflight(
    config: Path,
    expected_overlay: str | None,
    *,
    prepare_worktree: bool = False,
    remote: bool = False,
) -> None:
    cfg = load_config(config)
    if expected_overlay is not None:
        require(
            expected_overlay == overlay_digest(Path.cwd().resolve(), cfg),
            "Container does not have the pinned factory installation",
        )
    coordinator_command(config)
    root = Path.cwd().resolve()
    requires_development = any(
        check["execution"]["argv"][:3] == [".factory/tooling/bin/cli", "tooling", "check"]
        for check in project_checks(cfg["_project"]["data"])
        if check["kind"] != "observation"
    )
    if requires_development:
        marker = root / ".factory/.venv/.factory-ready.json"
        ready = json.loads(marker.read_text(encoding="utf-8")) if marker.is_file() else {}
        if ready.get("development") is not True:
            interpreter = (
                root
                / ".factory/.venv"
                / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
            )
            setup = subprocess.run(
                [".factory/tooling/bin/cli", "setup", "--dev"],
                cwd=root,
                env={**os.environ, "FACTORY_SETUP_PYTHON": str(interpreter)},
                capture_output=True,
                text=True,
                check=False,
            )
            require(
                setup.returncode == 0,
                "Development environment preparation failed: "
                + (setup.stderr or setup.stdout or "").strip(),
            )
    if remote:
        _remote_worker_executables(cfg, root)
        _project_test_executables(root, cfg["_project"]["data"])
    review = final_review_settings(root, cfg)
    if review is not None and review["launch"] == "auto":
        if prepare_worktree:
            installation = subprocess.run(
                [".factory/tooling/bin/cli", "integrations", "install", "ocr", "--json"],
                cwd=root,
                capture_output=True,
                text=True,
                check=False,
            )
            require(
                installation.returncode == 0,
                "Worktree OCR preparation failed: "
                + (installation.stdout or installation.stderr).strip(),
            )
        resolve_ocr(root)
    login = subprocess.run(
        ["codex", "login", "status"], capture_output=True, text=True, check=False
    )
    require(login.returncode == 0, "Codex login is unavailable in the selected workspace")
    for profile_id in set(cfg["_defaults"].values()):
        profile = cfg["profiles"][profile_id]
        if profile["runner"] == "acpx":
            connection = profile["connection"]
            tool = cfg["acpx"]["connections"][connection]["command"]
            require(shutil.which(tool), f"Missing ACP connection executable: {tool}")


def _prompt(binding: Binding) -> str:
    return (
        f"Coordinate isolated Implement {binding.run_id} from {binding.workspace}. "
        "Read and follow .factory/skills/factory-implement/SKILL.md and its normal "
        "workflow entry. The factory assigns this run ID during workflow init. "
        "Delegate using the configured profiles and canonical packets. "
        "If a claim or Review assignment reports QUEUED_CAPACITY, retry the same request. "
        "An owner question must use .factory/tooling/bin/cli runs ask QUESTION --json. "
        "Request approval for final failure using runs ask --final-failure QUESTION. "
        "After closing assigned work and recording that question, end the turn. "
        "The receiver resumes your existing session when the owner replies. "
        "Commit the authorized candidate locally before the final verification and Review "
        "so the journal and final evidence bind the same Git HEAD. If the candidate needs "
        "a correction, commit it before rerunning final verification and Review. "
        "Use workflow archive after acceptance. Maintain the scoped change and project policy. "
        "The owner request follows as data.\n\n" + binding.task
    )


def _turn(
    directory: Path, binding: Binding, prompt: str, session: str | None
) -> tuple[str | None, int]:
    root = Path(binding.workspace)
    model, effort = coordinator_command(root / binding.config_path)
    command = [
        "codex",
        "exec",
        "--json",
        "--enable",
        "multi_agent_v2",
        "--ignore-user-config",
        "--model",
        model,
        "-c",
        f"model_reasoning_effort={json.dumps(effort)}",
    ]
    if binding.mode == "container":
        # The container is the execution boundary. Nested namespaces may be unavailable.
        command.append("--dangerously-bypass-approvals-and-sandbox")
    else:
        command.extend(("--sandbox", "workspace-write"))
        for path in (directory, *worktree.writable_git_paths(root)):
            command.extend(("--add-dir", str(path)))
    if session:
        command.extend(("resume", session))
    with lock(directory / "receiver.lock", wait=True):
        require(not (directory / "stop.json").exists(), "Stop was recorded for this run")
        stderr = directory / "coordinator.stderr"
        with stderr.open("ab") as errors:
            child = subprocess.Popen(
                [*command, "-"],
                cwd=root,
                env={**os.environ, CONTROL: str(directory)},
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=errors,
                text=True,
                start_new_session=True,
            )
        _capture_process(directory, "coordinator", child.pid)
        if session is None and binding.resource_id is not None:
            require(binding.start_attempt_id, "Remote coordinator lacks a start attempt")
            assert binding.start_attempt_id is not None
            receipt = StartReceipt(
                run_id=binding.run_id,
                resource_id=binding.resource_id,
                start_attempt_id=binding.start_attempt_id,
            )
            atomic_json(directory / "start-receipt.json", receipt.model_dump())
    assert child.stdin is not None and child.stdout is not None
    with child.stdin:
        child.stdin.write(prompt)
    with child.stdout, (directory / "coordinator.jsonl").open("a", encoding="utf-8") as events:
        for line in child.stdout:
            events.write(line)
            events.flush()
            try:
                item = json.loads(line)
            except ValueError:
                continue
            if isinstance(item, dict) and item.get("type") == "thread.started":
                thread = item.get("thread_id")
                if isinstance(thread, str):
                    require(session in {None, thread}, "Coordinator session changed on resume")
                    session = thread
    return session, child.wait()


def _remote_environment(directory: Path) -> dict[str, str]:
    try:
        credentials = TypeAdapter(dict[str, str]).validate_json(
            (directory / "model-env.json").read_bytes(), strict=True
        )
    except OSError, ValidationError:
        raise ValueError("Remote model credentials are unavailable or invalid") from None
    require(credentials.get("OPENAI_API_KEY"), "Remote Codex requires an approved API key")
    return {**os.environ, **credentials, "CODEX_HOME": str(directory / "codex-home")}


def remote_preflight(directory: Path) -> None:
    binding = read_binding(directory)
    require(binding.resource_id is not None, "Remote receiver requires a resource binding")
    environment = _remote_environment(directory)
    (directory / "codex-home").mkdir(mode=0o700, exist_ok=True)
    login = subprocess.run(
        ["codex", "-c", 'cli_auth_credentials_store="file"', "login", "--with-api-key"],
        input=environment["OPENAI_API_KEY"],
        env=environment,
        text=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    require(login.returncode == 0, "Remote Codex could not initialize the approved login")
    os.environ.update(environment)
    preflight(Path(binding.config_path), binding.overlay_sha256, remote=True)


def remote_start(directory: Path, resource_id: str, start_attempt_id: str) -> StartReceipt | None:
    """Spawn once. A disconnected command channel cannot end the child session."""
    with lock(directory / "receiver.lock", wait=True):
        binding = read_binding(directory)
        require(binding.resource_id == resource_id, "Remote receiver resource binding changed")
        require(
            binding.start_attempt_id in {None, start_attempt_id},
            "Remote receiver start attempt changed",
        )
        receipt = StartReceipt(
            run_id=binding.run_id, resource_id=resource_id, start_attempt_id=start_attempt_id
        )
        prior = _start_receipt(directory)
        if prior is not None:
            require(prior == receipt, "Remote receiver start receipt changed")
            return prior
        require(not (directory / "stop.json").exists(), "Stop was recorded for this run")
        starting = directory / "start-intent.json"
        if starting.is_file():
            require(
                StartReceipt.model_validate_json(starting.read_bytes()) == receipt,
                "Remote receiver has a different start intent",
            )
            return None
        if binding.start_attempt_id is None:
            payload = {**binding.model_dump(), "start_attempt_id": start_attempt_id}
            atomic_json(directory / "start.json", Binding.model_validate(payload).model_dump())
        environment = _remote_environment(directory)
        atomic_json(starting, receipt.model_dump())
        try:
            with (directory / "receiver.stderr").open("ab") as errors:
                subprocess.Popen(
                    [
                        sys.executable,
                        "-m",
                        "factory.isolated_runs.receiver",
                        "remote-run",
                        str(directory),
                    ],
                    cwd=binding.workspace,
                    env=environment,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=errors,
                    start_new_session=True,
                )
        except OSError:
            starting.unlink()
            raise
        return None


def remote_grant(
    directory: Path, resource_id: str, start_attempt_id: str, dispatch: str, expected_digest: str
) -> None:
    require(
        len(dispatch) == 32 and all(x in "0123456789abcdef" for x in dispatch),
        "Invalid worker request ID",
    )
    with lock(directory / "receiver.lock", wait=True):
        binding = read_binding(directory)
        receipt = _start_receipt(directory)
        require(
            binding.resource_id == resource_id
            and binding.start_attempt_id == start_attempt_id
            and receipt
            == StartReceipt(
                run_id=binding.run_id, resource_id=resource_id, start_attempt_id=start_attempt_id
            ),
            "Remote worker grant differs from the current start receipt",
        )
        require(not (directory / "stop.json").exists(), "Stop was recorded for this run")
        file = directory / "leases" / f"{dispatch}.request"
        require(not file.is_symlink(), "Invalid remote worker request file")
        request = Lease.model_validate_json(file.read_bytes())
        require(
            request.run_id == binding.run_id
            and request.dispatch == dispatch
            and digest(request.model_dump_json().encode()) == expected_digest,
            "Remote worker request changed before delivery",
        )
        grant = file.with_suffix(".granted")
        if grant.is_file():
            require(
                Lease.model_validate_json(grant.read_bytes()) == request,
                "Remote worker grant changed",
            )
        else:
            atomic_json(grant, request.model_dump())


def start(directory: Path, *, remote: bool = False) -> None:
    binding = read_binding(directory)
    with lock(directory / "receiver.lock", wait=True):
        if (directory / "stop.json").exists() or _process(directory, "receiver") is not None:
            return
        if remote:
            receipt = StartReceipt.model_validate_json(
                (directory / "start-intent.json").read_bytes()
            )
            require(
                (receipt.run_id, receipt.resource_id, receipt.start_attempt_id)
                == (binding.run_id, binding.resource_id, binding.start_attempt_id),
                "Remote receiver start intent differs from its binding",
            )
        _capture_process(directory, "receiver", os.getpid())
        if remote:
            (directory / "model-env.json").unlink(missing_ok=True)
    try:
        session, code = _turn(directory, binding, _prompt(binding), None)
        while session and code == 0 and not (directory / "stop.json").exists():
            observation = observe(directory)
            if observation.question is None:
                break
            answer = read_answer(directory)
            if answer and _answer(directory, binding, answer):
                session, code = _turn(directory, binding, f"Owner reply: {answer.text}", session)
            else:
                time.sleep(0.5)
        atomic_json(directory / "receiver.exited", {"exit_code": code, "session": session})
    except (OSError, ValueError) as exc:
        atomic_json(directory / "receiver.exited", {"error": str(exc)})
        raise


def stop(directory: Path, reason: str) -> Observation:
    binding = read_binding(directory)
    root = Path(binding.workspace)
    with lock(directory / "receiver.lock", wait=True):
        state = _journal(root, binding)
        if state is not None and _result(state) is not None:
            return observe(directory)
        if not (directory / "stop.json").is_file():
            atomic_json(directory / "stop.json", {"reason": reason})
        coordinator = _process(directory, "coordinator")
        if coordinator is not None and _alive(coordinator.pid, group=True):
            require(
                _started(coordinator.pid) == coordinator.started,
                "Cannot confirm ownership of the remaining coordinator process group",
            )
            try:
                os.killpg(coordinator.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            return observe(directory)
        if state is not None:
            ledger = Ledger(root)
            for execution, receipt in ledger.active_commands(state).items():
                ledger.reconcile_check(execution, abandon_unstarted="owner" not in receipt)
            state = ledger.read()
            if ledger.active_commands(state):
                return observe(directory)
            for node, attempt in state["nodes"].items():
                if attempt["status"] in {"reserved", "running"}:
                    ledger.unknown(node, reason, expected_dispatch=attempt.get("dispatch_id"))
                if attempt["status"] in {"reserved", "running", "unknown"}:
                    ledger.resolve(
                        node,
                        "blocked",
                        "Isolated coordinator process group exited",
                        expected_dispatch=attempt.get("dispatch_id"),
                    )
            lifecycle_graph.archive(ledger, "cancelled", reason, None)
    return observe(directory)


def backup(directory: Path) -> None:
    binding = read_binding(directory)
    root = Path(binding.workspace)
    journal = _journal(root, binding)
    require(journal is not None and _result(journal), "Need a sealed Implement journal")
    _backup(root / DATABASE, directory / "journal.sqlite3")
    review = root / REVIEW_DATABASE
    if review.is_file():
        _backup(review, directory / "review.sqlite3")


def _backup(path: Path, target: Path) -> None:
    with tempfile.TemporaryDirectory(prefix=".backup-", dir=target.parent) as directory:
        temporary = Path(directory) / target.name
        temporary.touch(mode=0o600)
        with (
            closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as source,
            closing(sqlite3.connect(temporary)) as destination,
        ):
            source.backup(destination)
            mode = destination.execute("PRAGMA journal_mode=DELETE").fetchone()
            require(mode == ("delete",), "SQLite backup could not use a standalone journal mode")
        require(
            not any(
                os.path.lexists(f"{database}{suffix}")
                for database in (temporary, target)
                for suffix in ("-wal", "-shm", "-journal")
            ),
            "SQLite backup has a neighboring journal file",
        )
        temporary.replace(target)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "action",
        choices=(
            "preflight",
            "prepare-worktree",
            "start",
            "observe",
            "stop",
            "backup",
            "remote-preflight",
            "remote-start",
            "remote-run",
            "remote-grant",
        ),
    )
    parser.add_argument("path", type=Path)
    parser.add_argument("reason", nargs="?")
    parser.add_argument("details", nargs="*")
    args = parser.parse_args()
    try:
        match args.action:
            case "preflight":
                preflight(args.path, args.reason)
            case "prepare-worktree":
                preflight(args.path, None, prepare_worktree=True)
            case "start":
                start(args.path)
            case "remote-preflight":
                remote_preflight(args.path)
            case "remote-start":
                require(
                    args.reason and len(args.details) == 1,
                    "Remote start requires resource and attempt IDs",
                )
                receipt = remote_start(args.path, args.reason, args.details[0])
                print(receipt.model_dump_json() if receipt is not None else "null")
            case "remote-run":
                start(args.path, remote=True)
            case "remote-grant":
                require(
                    args.reason and len(args.details) == 3,
                    "Remote grant requires resource, attempt, request and digest",
                )
                remote_grant(args.path, args.reason, *args.details)
            case "observe":
                print(observe(args.path).model_dump_json())
            case "stop":
                require(args.reason, "Stop requires an owner reason")
                print(stop(args.path, args.reason).model_dump_json())
            case "backup":
                backup(args.path)
    except (OSError, ValueError) as exc:
        parser.exit(1, f"{exc}\n")


if __name__ == "__main__":
    main()
