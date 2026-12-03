"""Run and observe the detached Implement coordinator inside its own environment."""

import argparse
import json
import os
import shutil
import signal
import sqlite3
import subprocess
import time
import uuid
from contextlib import closing
from pathlib import Path
from typing import Literal

from pydantic import Field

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
)
from factory.isolated_runs.project import overlay_digest
from factory.ocr import resolve_ocr
from factory.project.profile_io import parse_yaml
from factory.runtime.contracts import State
from factory.runtime.final_review import settings as final_review_settings
from factory.runtime.scheduling import lifecycle_graph
from factory.runtime.scheduling.orchestrator_graph import assignment_ticket
from factory.runtime.workflow import Ledger
from factory.runtime.workflow_config import load_config, validate_settings
from factory.runtime.workflow_core import atomic_json, lock, require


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
        return stat.rsplit(")", 1)[1].split()[19]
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


def observe(directory: Path) -> Observation:
    binding = read_binding(directory)
    receiver = _process(directory, "receiver")
    process = "unstarted"
    if receiver:
        started = _started(receiver.pid)
        process = "alive" if started == receiver.started else "unknown" if started else "exited"
    if (directory / "receiver.exited").is_file():
        process = "exited"
    state = _journal(Path(binding.workspace), binding)
    if state is None:
        return Observation(process=process)
    raw_question = state.get("isolated_question")
    first_worker_at = next(
        (event["at"] for event in state["events"] if event["event"] == "packet_confirmed"), None
    )
    return Observation(
        process=process,
        journal=DATABASE,
        result=_result(state),
        question=Question.model_validate(raw_question) if raw_question is not None else None,
        first_worker_at=first_worker_at,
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
        question = Question(id="question-" + uuid.uuid4().hex[:12], text=text, purpose=purpose)
        state["isolated_question"] = {
            "id": question.id,
            "text": question.text,
            "purpose": question.purpose,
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


def preflight(
    config: Path, expected_overlay: str | None, *, prepare_worktree: bool = False
) -> None:
    cfg = load_config(config)
    if expected_overlay is not None:
        require(
            expected_overlay == overlay_digest(Path.cwd().resolve(), cfg),
            "Container does not have the pinned factory installation",
        )
    coordinator_command(config)
    root = Path.cwd().resolve()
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


def start(directory: Path) -> None:
    binding = read_binding(directory)
    with lock(directory / "receiver.lock", wait=True):
        if (directory / "stop.json").exists() or _process(directory, "receiver") is not None:
            return
        _capture_process(directory, "receiver", os.getpid())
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
    temporary = target.with_suffix(".pending")
    with (
        closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as source,
        closing(sqlite3.connect(temporary)) as destination,
    ):
        source.backup(destination)
    os.replace(temporary, target)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "action", choices=("preflight", "prepare-worktree", "start", "observe", "stop", "backup")
    )
    parser.add_argument("path", type=Path)
    parser.add_argument("reason", nargs="?")
    args = parser.parse_args()
    try:
        match args.action:
            case "preflight":
                preflight(args.path, args.reason)
            case "prepare-worktree":
                preflight(args.path, None, prepare_worktree=True)
            case "start":
                start(args.path)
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
