"""Execute a registered check as a command worker and record its process evidence."""

from __future__ import annotations

import json
import math
import os
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator, Sequence
from contextlib import ExitStack, contextmanager
from hashlib import sha256
from pathlib import Path
from typing import TYPE_CHECKING

from pydantic import TypeAdapter, ValidationError

from factory import file_reader
from factory.checks import factory_check
from factory.checks.command import Execution
from factory.checks.contracts import ExecutableCheck, TestSelection
from factory.database.sqlite import header_reader
from factory.database.sqlite.adapter import (
    project_store,
    storage_file,
    storage_lock,
    use_project_store,
)
from factory.environment import use_environment
from factory.isolated_runs.binding import (
    CONTROL,
    control_directory,
    mutation,
    read_binding,
    require_copy_grant,
)
from factory.isolated_runs.service import (
    detached_receiver_command,
    installed_interpreter,
    launch_generation,
    protected_directory,
    require_installed_interpreter,
)
from factory.processes.publication import move_new
from factory.project.profile_io import use_project_locations
from factory.project.profile_rules import check_definition, registered_check
from factory.runtime import verification as engine_verification
from factory.runtime.commands import verification, windows_job
from factory.runtime.commands.boundary import (
    capture_project_command,
    make_for_project,
    run_project_process,
    state_paths,
)
from factory.runtime.commands.conditions import check_execution, environment_current
from factory.runtime.commands.execution import CheckExecution
from factory.runtime.commands.process import ProcessResult, exit_error
from factory.runtime.commands.workspace import CheckWorkspace, check_workspace
from factory.runtime.contracts import (
    ExecutionReceipt,
    ProcessFacts,
    ProcessOwner,
    ReportedCheckRuntime,
    StageFacts,
)
from factory.runtime.transport.evidence import file_hash
from factory.runtime.workflow_config import check_config
from factory.runtime.workflow_core import (
    Invalid,
    atomic_json,
    read_json,
    relative,
    require,
    snapshot,
)
from factory.runtime.workflow_core import lock as lock

if TYPE_CHECKING:
    from factory.project.contracts import ProjectData
    from factory.runtime.run_journal import RunJournal


PROCESS_OWNER = TypeAdapter[ProcessOwner](ProcessOwner)
PROCESS_FACTS = TypeAdapter[ProcessFacts](ProcessFacts)
REPORTED_RUNTIME = TypeAdapter[ReportedCheckRuntime](ReportedCheckRuntime)
RUNTIME_MARKER = b"FACTORY_CHECK_RUNTIME "


def artifact(root: Path, record: ExecutionReceipt, suffix: str) -> Path:
    return storage_file(root, record["output"] + suffix)


def _command_incarnation(process: int) -> str | None:
    try:
        boot = Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip()
        stat = Path(f"/proc/{process}/stat").read_text(encoding="ascii")
        started = stat.rsplit(")", 1)[1].split()[19]
    except OSError, IndexError, UnicodeError:
        return None
    return f"{boot}:{started}"


def _checks_use_control(root: Path) -> bool:
    """Shared and standalone checks in the same checkout need the same owner."""
    selection = project_store(root)
    return selection is not None and root.resolve() == selection.project.checkout.root.directory


def active_timing(
    root: Path, execution_id: str, record: ExecutionReceipt
) -> tuple[str, float] | None:
    owner = record.get("owner")
    if (
        os.name != "posix"
        or not owner
        or owner["execution_id"] != execution_id
        or record["status"] != "RUNNING"
    ):
        return None
    try:
        marker = storage_file(
            root,
            ".factory/memory/project-checks-owner.json",
            review=True,
            control=_checks_use_control(root),
        )
        state = read_json(marker)
        if not isinstance(state, dict):
            return None
        child, group = state.get("child"), state.get("pid")
        deadline, stage = state.get("deadline_monotonic"), state.get("stage")
        allowed = {
            record["spec"]["id"],
            *(item["spec"]["id"] for item in record.get("composite_stages", [])),
        }
        if (
            state.get("kind") != "implement"
            or state.get("owner") != execution_id
            or group != owner["process_group"]
            or type(child) is not int
            or child < 1
            or not isinstance(deadline, float)
            or not math.isfinite(deadline)
            or not isinstance(stage, str)
            or stage not in allowed
            or os.getpgid(child) != group
        ):
            return None
        identity = _command_incarnation(child)
        if identity is None or identity != state.get("child_incarnation"):
            return None
    except OSError, ValueError:
        return None
    return stage, deadline - time.monotonic()


def timed_process(
    marker: Path,
    execution_id: str,
    stage: str,
    execution: object,
    cwd: Path,
    output: Path,
    *,
    project_root: Path,
    env: dict[str, str] | None = None,
    writable: Sequence[Path] = (),
    writable_files: Sequence[Path] = (),
    workspace: CheckWorkspace | None = None,
) -> ProcessResult:
    owner = {"kind": "implement", "owner": execution_id, "pid": os.getpid()}

    def started(child: int, deadline: float) -> None:
        atomic_json(
            marker,
            {
                **owner,
                "stage": stage,
                "child": child,
                "deadline_monotonic": deadline,
                "child_incarnation": _command_incarnation(child),
            },
        )

    try:
        return run_project_process(
            execution,
            cwd,
            output,
            separate_group=False,
            on_deadline=started,
            env=env,
            project_root=project_root,
            writable=writable,
            writable_files=writable_files,
            workspace=workspace,
        )
    finally:
        atomic_json(marker, owner)


def launch(
    root: Path,
    execution_id: str,
    record: ExecutionReceipt,
) -> subprocess.Popen[bytes]:
    """Raise OSError only when the supervisor is known not to have started."""
    from factory.project.profile_io import detached_config_project

    process: subprocess.Popen[bytes] | None = None
    try:
        selection = project_store(root)
        detached = detached_config_project(root)
        binding = []
        engine = Path(__file__).resolve().parents[2]
        interpreter = sys.executable
        if selection is not None:
            engine = selection.installation.engine
            interpreter = str(installed_interpreter(selection.installation))
            require(
                selection.workspace.root.directory == root,
                "Check worker workspace differs from its binding",
            )
            binding = [
                selection.installation.home.path,
                selection.project.checkout.root.path,
                selection.project.local_id,
                selection.run_id or "",
            ]
        if detached is not None:
            from factory.isolated_runs.docker import SCRATCH

            directory = control_directory()
            require(directory == Path(SCRATCH), "Detached check worker lacks its bound receiver")
            assert directory is not None
            actual = read_binding(directory)
            generation = actual.detached_runtime_sha256
            require(
                generation is not None and actual.workspace == str(root),
                "Detached check worker binding changed",
            )
            assert generation is not None
            argv = list(detached_receiver_command(generation, "run-check", execution_id))
        else:
            argv = [
                interpreter,
                "-E",
                "-s",
                "-B",
                "-P",
                "-c",
                "import runpy, sys; sys.path.insert(0, sys.argv.pop(1)); "
                "runpy.run_module('factory.runtime.command_worker', run_name='__main__')",
                str(engine),
                str(root),
                execution_id,
                *binding,
            ]
        # A source receiver may be bound only in the parent's ContextVar. Keep
        # that restriction when the supervisor starts a fresh interpreter.
        environment = None
        if selection is None and detached is None and (control := control_directory()) is not None:
            environment = {**os.environ, CONTROL: str(control)}
        with artifact(root, record, ".supervisor.log").open("ab") as diagnostics:
            process = subprocess.Popen(
                argv,
                stdin=subprocess.DEVNULL,
                stdout=diagnostics,
                stderr=diagnostics,
                start_new_session=os.name == "posix",
                cwd=root if selection is not None or detached is not None else None,
                env=environment,
            )
    except (Invalid, OSError) as exc:
        if process is not None:
            raise RuntimeError("Supervisor start acknowledgement was lost") from exc
        if isinstance(exc, OSError):
            raise
        raise OSError(str(exc)) from exc
    return process


def group_live(pid: int) -> bool:
    try:
        os.killpg(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


@contextmanager
def project_check_resource(root: Path, owner: str, *, wait: bool = False) -> Iterator[Path]:
    """Serialize physical project checks, retaining ownership through unknown exits."""
    control = _checks_use_control(root)
    with storage_lock(
        root, ".factory/memory/project-checks.lock", wait=wait, review=True, control=control
    ):
        marker = storage_file(
            root, ".factory/memory/project-checks-owner.json", review=True, control=control
        )
        if marker.is_file():
            active = read_json(marker)
            if active.get("kind") == "implement":
                execution_id, pid = active["owner"], active["pid"]
                live = windows_job.live(execution_id) if os.name == "nt" else group_live(pid)
                if not live:
                    marker.unlink()
            if marker.is_file():
                require(
                    active.get("owner") == owner,
                    "project-checks has an unresolved owner; reconcile the original execution",
                )
        yield marker


def own(ledger: RunJournal, execution_id: str) -> tuple[ExecutionReceipt, ProjectData]:
    # A delayed supervisor rechecks the durable intent before running any project code.
    for attempt in range(100):
        try:
            with ledger.locked():
                state = ledger.read()
                record = state.get("executions", {}).get(execution_id)
                if record is None or record["status"] != "RUNNING":
                    raise Invalid("Command intent is no longer active")
                require(
                    state["nodes"][record["node_id"]]["dispatch_id"] == record["dispatch_id"],
                    "Command launch dispatch changed",
                )
                require(
                    state["nodes"][record["node_id"]]["status"] == "running",
                    "Command launch dispatch is not running",
                )
                node = next(n for n in state["graph"]["nodes"] if n["id"] == record["node_id"])
                if "engine_grant" in record:
                    require(
                        execution_id
                        == CheckExecution.request_key(
                            record["run_id"],
                            record["node_id"],
                            record["dispatch_id"],
                            record["request_id"],
                        ),
                        "Verification supervisor request identity changed",
                    )
                    engine_verification.require_current(ledger, state, node, record)
                else:
                    check_config(state)
                    ledger.check_sources(state, state["graph"]["tasks"][node["task"]])
                require("owner" not in record, "Command already has a launcher")
                if os.name == "nt":
                    windows_job.enter(execution_id)
                else:
                    require(os.getpgrp() == os.getpid(), "Supervisor must lead its process group")
                record["owner"] = PROCESS_OWNER.validate_python(
                    {
                        "execution_id": execution_id,
                        "process_group": os.getpid(),
                        "platform": os.name,
                    }
                )
                ledger.save(state, "check_process", node=node["id"], execution_id=execution_id)
                return record, state["config"]["_project"]["data"]
        except Invalid as exc:
            if not str(exc).startswith("Ledger locked") or attempt == 99:
                raise
            time.sleep(0.02)
    raise AssertionError("unreachable")


def reported_runtime(log: Path) -> ReportedCheckRuntime | None:
    """Read one runtime record emitted by the registered check itself."""
    report = None
    line_start = True
    with file_reader.open_binary(log) as stream:
        while line := stream.readline(4097):
            if line_start and line.startswith(RUNTIME_MARKER):
                if report is not None or len(line) > 4096:
                    return None
                try:
                    report = REPORTED_RUNTIME.validate_json(line[len(RUNTIME_MARKER) :])
                except ValidationError:
                    return None
            line_start = line.endswith(b"\n")
    return report


def supervise(ledger: RunJournal, execution_id: str) -> None:
    with project_check_resource(ledger.root, execution_id, wait=True) as marker:
        engine = "engine_grant" in ledger.read()["executions"][execution_id]
        if engine:
            with mutation(ledger.root):
                record, profile = own(ledger, execution_id)
        else:
            record, profile = own(ledger, execution_id)
        atomic_json(marker, {"kind": "implement", "owner": execution_id, "pid": os.getpid()})
        _execute(ledger, execution_id, record, profile, marker=marker)
        marker.unlink()


def _run_factory_check(
    marker: Path,
    execution_id: str,
    stage: str,
    execution: Execution,
    cwd: Path,
    log: Path,
    *,
    project_root: Path,
) -> tuple[ProcessResult, factory_check.Report | None]:
    cwd = cwd.resolve()
    environment = cwd / factory_check.DEVELOPMENT_ENVIRONMENT
    report_dir = log.with_suffix(".factory-check")

    make_env = factory_check.make_environment()

    def capture(argv: list[str], directory: Path) -> tuple[int, str]:
        result = capture_project_command(
            argv,
            directory,
            project_root=project_root,
            env=make_env,
            timeout=30,
        )
        return result.returncode, result.stdout

    try:
        identity = factory_check.identify_subject(cwd)
        environment_sha = factory_check.file_sha256(environment / ".factory-ready.json")
        runner_sha = factory_check.runner_digest(cwd)
        make = make_for_project(project_root, cwd, make_env)
        stage_names = factory_check.declared_stages(cwd, make=make, capture=capture)
        if report_dir.exists():
            raise ValueError("Factory check report directory already exists")
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        return {"exit_code": None, "error": f"Factory check preparation failed: {exc}"}, None
    with tempfile.TemporaryDirectory(prefix="factory-implement-check-") as temporary:
        report_folder = Path(temporary).resolve()
        argv = factory_check.check_argv(cwd, cwd, environment, report_folder, make=make)
        result = timed_process(
            marker,
            execution_id,
            stage,
            {"argv": argv, "cwd": ".", "timeout_seconds": execution["timeout_seconds"]},
            cwd,
            log,
            env=make_env,
            project_root=project_root,
            writable=(report_folder,),
        )
        try:
            factory_check.retain_report(report_folder, report_dir)
        except (OSError, ValueError) as exc:
            retention_error = f"Could not retain factory check report: {exc}"
            return {
                "exit_code": result["exit_code"],
                "error": f"{result['error']}\nSecondary: {retention_error}"
                if result["error"]
                else retention_error,
            }, None
    code = result["exit_code"]
    if result["error"] or code is None or code < 0:
        return result, None
    try:
        report_path = report_dir / "result.json"
        report, report_sha = factory_check.read_report(
            report_path, cwd, identity, stage_names, code
        )
        REPORTED_RUNTIME.validate_python(
            {"python": report["python"].partition(" ")[0], "executable": report["executable"]}
        )
        if environment_sha != factory_check.file_sha256(environment / ".factory-ready.json"):
            raise ValueError("Factory development environment changed during the check")
        if runner_sha != factory_check.runner_digest(cwd):
            raise ValueError("Factory development runner changed during the check")
        receipt = {
            "report": str(report_path.relative_to(log.parent)),
            "report_sha256": report_sha,
            "runner_sha256": runner_sha,
            "environment_sha256": environment_sha,
            **identity,
        }
        with log.open("a", encoding="utf-8") as stream:
            stream.write("\nFACTORY_CHECK_REPORT " + json.dumps(receipt, sort_keys=True) + "\n")
            stream.flush()
            os.fsync(stream.fileno())
    except (OSError, ValueError) as exc:
        return {
            "exit_code": code,
            "error": f"Factory check report could not be verified: {exc}",
        }, None
    return result, report


def _run_filtered_make(
    marker: Path,
    execution_id: str,
    stage: str,
    execution: Execution,
    cwd: Path,
    log: Path,
    *,
    project_root: Path,
) -> tuple[ProcessResult, TestSelection | None, list[verification.Verification]]:
    def launch_check(argv: list[str], env: dict[str, str], reports: Path) -> ProcessResult:
        return timed_process(
            marker,
            execution_id,
            stage,
            {"argv": argv, "cwd": ".", "timeout_seconds": execution["timeout_seconds"]},
            cwd,
            log,
            env=env,
            project_root=project_root,
            writable=(reports,),
        )

    return verification.run_filtered_make(
        execution,
        cwd,
        log,
        launch_check,
        resolve_make=lambda env: make_for_project(project_root, cwd.resolve(), env),
        retain=factory_check.retain_report,
    )


def _generator_view(root: Path, draft: Path, cwd: Path, outputs: Sequence[str]) -> None:
    """Keep reads available while giving output paths private file identities."""
    checkout_paths = [relative(root, name) for name in outputs]
    protected = (root / ".git", *state_paths(root))
    require(
        all(not path.is_relative_to(item) for path in checkout_paths for item in protected),
        "Generator output overlaps protected checkout state",
    )
    output_paths = {path.relative_to(root) for path in checkout_paths}
    directories = {cwd.relative_to(root)}
    for name in [*output_paths, *directories]:
        directories.update(name.parents)
    for name in sorted(directories, key=lambda path: len(path.parts)):
        private = draft / name
        private.mkdir()
        original = root / name
        if not original.exists():
            continue
        for child in original.iterdir():
            key = name / child.name
            if key in directories:
                continue
            if key in output_paths:
                require(child.is_file(), f"Generator output is not a regular file: {key}")
                shutil.copy2(child, private / child.name)
            else:
                (private / child.name).symlink_to(child)


def _capture_generator_outputs(
    draft: Path, staging: Path, outputs: Sequence[str]
) -> dict[str, str]:
    """Seal bytes in storage to which the project command has no write grant."""
    checksums = {}
    for name in outputs:
        source = relative(draft, name)
        try:
            descriptor = os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            checksums[name] = "DELETED"
            continue
        with os.fdopen(descriptor, "rb") as stream:
            info = os.fstat(stream.fileno())
            require(
                stat.S_ISREG(info.st_mode) and info.st_nlink == 1,
                f"Generator output is not a private regular file: {name}",
            )
            staged = staging / name
            staged.parent.mkdir(parents=True, exist_ok=True)
            checksum = sha256()
            remaining = info.st_size
            with staged.open("xb") as writer:
                while remaining:
                    chunk = stream.read(min(remaining, 128 * 1024))
                    require(bool(chunk), f"Generator output changed during capture: {name}")
                    writer.write(chunk)
                    checksum.update(chunk)
                    remaining -= len(chunk)
                writer.flush()
                os.fsync(writer.fileno())
            current = os.fstat(stream.fileno())
            require(
                (current.st_size, current.st_ctime_ns, current.st_mtime_ns)
                == (info.st_size, info.st_ctime_ns, info.st_mtime_ns),
                f"Generator output changed during capture: {name}",
            )
            staged.chmod(stat.S_IMODE(info.st_mode) & 0o777)
            checksums[name] = checksum.hexdigest()
    return checksums


def _publish_generator_outputs(
    ledger: RunJournal,
    execution_id: str,
    record: ExecutionReceipt,
    staging: Path,
    before: dict[str, str],
    outputs: dict[str, str],
) -> None:
    with ledger.locked(wait=True):
        state = ledger.read()
        current = state["executions"][execution_id]
        dispatch = state["nodes"][record["node_id"]]
        require(
            state["status"] == "active"
            and current["status"] == "RUNNING"
            and current.get("owner") == record["owner"]
            and dispatch["status"] == "running"
            and dispatch["dispatch_id"] == record["dispatch_id"],
            "Generator assignment changed before publication",
        )
        check_config(state)
        node = next(n for n in state["graph"]["nodes"] if n["id"] == record["node_id"])
        ledger.check_sources(state, state["graph"]["tasks"][node["task"]])
        scope = record["input_scope"]
        require(
            snapshot(ledger.root, scope) == before, "Generator inputs changed before publication"
        )
        for name, checksum in outputs.items():
            target = relative(ledger.root, name)
            if checksum == "DELETED":
                target.unlink(missing_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            staged = staging / name
            if before[name] == "DELETED":
                move_new(staged, target)
            else:
                os.replace(staged, target)


def _run_codegen(
    ledger: RunJournal,
    execution_id: str,
    record: ExecutionReceipt,
    marker: Path,
    cwd: Path,
    log: Path,
    before: dict[str, str],
) -> tuple[ProcessResult, dict[str, str] | None]:
    spec = record["spec"]
    execution = spec["execution"]
    outputs = execution["outputs"]
    result: ProcessResult = {"exit_code": None, "error": None}
    try:
        with tempfile.TemporaryDirectory(prefix="factory-generator-") as temporary:
            draft = Path(temporary).resolve() / "view"
            _generator_view(ledger.root, draft, cwd, outputs)
            result = timed_process(
                marker,
                execution_id,
                spec["id"],
                execution,
                draft / cwd.relative_to(ledger.root),
                log,
                project_root=ledger.root,
                writable_files=tuple(draft / path for path in outputs),
            )
            if result["error"] or result["exit_code"] != 0:
                return result, None
            # The staging directory is outside every process write grant and
            # on the checkout volume for atomic publication of regular files.
            with (
                mutation(ledger.root),
                tempfile.TemporaryDirectory(prefix=".factory-generated-", dir=ledger.root) as host,
            ):
                staging = Path(host)
                captured = _capture_generator_outputs(draft, staging, outputs)
                _publish_generator_outputs(ledger, execution_id, record, staging, before, captured)
            return result, captured
    except (OSError, ValueError) as exc:
        error = f"Generator output could not be published: {exc}"
        if not log.exists():
            with log.open("x", encoding="utf-8") as stream:
                stream.write(error + "\n")
        return {"exit_code": result["exit_code"], "error": error}, None


def _registered_formatting_paths(
    ledger: RunJournal, spec: ExecutableCheck, before: dict[str, str], after: dict[str, str]
) -> dict[str, str] | None:
    execution = spec["execution"]
    if (
        spec["id"] != "current-tooling-lint"
        or spec["kind"] != "static"
        or execution["argv"] != ["make", "lint"]
        or execution["cwd"] != "factories/current"
        or execution.get("outputs")
        or execution.get("result_format") is not None
        or any(
            os.environ.get(key)
            for key in ("SUBJECT", "MAKEFILES", "MAKEFLAGS", "GNUMAKEFLAGS", "MFLAGS")
        )
    ):
        return None
    policy = ledger.read()["config"]["_project"]["data"]
    try:
        expected = registered_check(policy, spec["id"], list(before))
        check_definition(expected, spec)
    except ValueError:
        return None
    # The checker's Ruff subprocess runs in Subject.factory, not the Make cwd.
    prefix = (Path(execution["cwd"]) / factory_check.FACTORY_DIRECTORY).as_posix() + "/"
    return {
        path.removeprefix(prefix): path
        for path in before
        if path.startswith(prefix) and before[path] != "DELETED" and before[path] == after.get(path)
    }


def _run_project_check(
    root: Path,
    marker: Path,
    execution_id: str,
    check_id: str,
    execution: Execution,
    cwd: Path,
    log: Path,
    before: dict[str, str],
) -> tuple[ProcessResult, list[verification.Verification] | None]:
    try:
        with check_workspace(root, cwd, execution.get("sandbox"), before) as view:
            started = time.time()
            result = timed_process(
                marker,
                execution_id,
                check_id,
                execution,
                view.cwd if view else cwd,
                log,
                project_root=root,
                workspace=view,
            )
            # Only structured checks need the private files. Log checks use the post-check snapshot.
            if view is None or not execution.get("result_format"):
                return result, None
            return result, verification.capture(
                log,
                view.cwd,
                started,
                result["exit_code"],
                result_format=execution.get("result_format"),
            )
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        if "sandbox" not in execution:
            raise
        error = f"Project check workspace failed: {exc}"
        if not log.exists():
            with log.open("x", encoding="utf-8") as stream:
                stream.write(error + "\n")
        return {"exit_code": None, "error": error}, [verification.invalid_report(error)]


def _execute(
    ledger: RunJournal,
    execution_id: str,
    record: ExecutionReceipt,
    profile: ProjectData,
    *,
    marker: Path,
) -> None:
    composite = record.get("composite_stages", [])
    stages = composite or [
        {"execution_id": execution_id, "spec": record["spec"], "output": record["output"]}
    ]
    results: dict[str, StageFacts] = {}
    scope = record["input_scope"]
    before_all = snapshot(ledger.root, scope)
    final_result: ProcessResult = {"exit_code": None, "error": "No stages executed"}
    try:
        launch_error = (
            "Command inputs drifted before launch"
            if before_all != record["files"]
            else "Command environment changed before launch"
            if not environment_current(ledger.root, record, profile)
            else None
        )
        for stage in stages:
            stage_id, spec, output = stage["execution_id"], stage["spec"], stage["output"]
            execution = check_execution(ledger.root, profile, spec["id"], spec["execution"])
            cwd = (
                ledger.root if execution["cwd"] == "." else relative(ledger.root, execution["cwd"])
            )
            before = snapshot(ledger.root, scope)
            if before != before_all:
                launch_error = launch_error or "Command inputs drifted before stage"
            log = storage_file(ledger.root, output)
            started = time.time()
            factory_runner = execution.get("runner") == "factory-check"
            filtered_make = verification.is_filtered_make(execution)
            filtered_observations: list[verification.Verification] = []
            verified_selection = None
            private_observations: list[verification.Verification] | None = None
            report = None
            generated = None
            if launch_error:
                with log.open("x", encoding="utf-8") as stream:
                    stream.write(launch_error + "\n")
                result: ProcessResult = {"exit_code": None, "error": launch_error}
            elif factory_runner:
                result, report = _run_factory_check(
                    marker,
                    execution_id,
                    spec["id"],
                    execution,
                    cwd,
                    log,
                    project_root=ledger.root,
                )
            elif filtered_make:
                result, verified_selection, filtered_observations = _run_filtered_make(
                    marker,
                    execution_id,
                    spec["id"],
                    execution,
                    cwd,
                    log,
                    project_root=ledger.root,
                )
            elif spec["kind"] == "codegen" and execution.get("outputs"):
                require(not composite, "Composite checks cannot publish generated files")
                result, generated = _run_codegen(
                    ledger, execution_id, record, marker, cwd, log, before
                )
            else:
                result, private_observations = _run_project_check(
                    ledger.root, marker, execution_id, spec["id"], execution, cwd, log, before
                )
            after = snapshot(ledger.root, scope)
            if any(before[p] != after[p] for p in scope if p not in execution.get("outputs", [])):
                result["error"] = "Files changed during check"
            if generated is not None and any(
                after[name] != value for name, value in generated.items()
            ):
                result["error"] = "Generated outputs changed after publication"
            verification_result = (
                private_observations
                if private_observations is not None
                else filtered_observations
                if filtered_make
                else verification.factory_check_observations(report)
                if report
                else []
                if factory_runner
                else verification.capture(
                    log,
                    cwd,
                    started,
                    result["exit_code"],
                    result_format=execution.get("result_format"),
                    formatting_paths=_registered_formatting_paths(ledger, spec, before, after),
                )
            )
            result["error"] = result["error"] or exit_error(result["exit_code"])
            selection = None
            if result["exit_code"] is not None and verification.requires_selection(
                spec, passed=result["exit_code"] == 0
            ):
                selection, problem = verification.selected_tests(
                    log,
                    spec,
                    before,
                    verification_result,
                    verified_selection=verified_selection,
                    composite_stage=bool(composite),
                )
                result["error"] = result["error"] or problem
            if (
                execution.get("result_format")
                and spec["kind"] == "tests"
                and not any(
                    item["counts"].get("completed_test_count", 0) > 0
                    for item in verification_result
                )
            ):
                result["error"] = result["error"] or (
                    f"Command exited with code {result['exit_code']} without evidence of "
                    "completed tests. Inspect the command log"
                    if result["exit_code"]
                    else "Missing nonempty structured test execution evidence"
                )
            if factory_runner or execution.get("result_format") or spec["kind"] == "tests":
                result["error"] = result["error"] or verification.observation_error(
                    execution, verification_result, passed=result["exit_code"] == 0
                )
            results[stage_id] = {
                "input_scope": scope,
                "files": before,
                "after_files": after,
                "mode": execution.get("mode"),
                "selection": selection,
                "verification": verification_result,
                "exit_code": result["exit_code"],
                "error": result["error"],
            }
            if "engine_grant" in record and log.is_file():
                results[stage_id]["output_hash"] = file_hash(log)
            if report:
                results[stage_id]["reported_runtime"] = REPORTED_RUNTIME.validate_python(
                    {
                        "python": report["python"].partition(" ")[0],
                        "executable": report["executable"],
                    }
                )
            elif (
                not factory_runner
                and result["exit_code"] is not None
                and (runtime := reported_runtime(log))
            ):
                results[stage_id]["reported_runtime"] = runtime
            final_result = result
            if result["error"] or result["exit_code"] != 0:
                break
        if composite:
            with storage_file(ledger.root, record["output"]).open("x", encoding="utf-8") as summary:
                for stage in composite:
                    facts = results.get(stage["execution_id"])
                    status = (
                        f"exit={facts['exit_code']} error={facts['error']}" if facts else "skipped"
                    )
                    summary.write(f"{stage['spec']['id']}: {status} ({stage['output']})\n")
                summary.flush()
                os.fsync(summary.fileno())
            results[execution_id] = {
                "input_scope": scope,
                "files": before_all,
                "after_files": snapshot(ledger.root, scope),
                "exit_code": final_result["exit_code"],
                "error": final_result["error"],
            }
            if "engine_grant" in record:
                results[execution_id]["output_hash"] = file_hash(
                    storage_file(ledger.root, record["output"])
                )
        result_facts = PROCESS_FACTS.validate_python(
            {"execution_id": execution_id, "process_group": os.getpid(), "stages": results}
        )
        with ledger.locked(wait=True):
            state = ledger.read()
            current = state["executions"][execution_id]
            require(
                current["status"] == "RUNNING"
                and current.get("owner") == record["owner"]
                and current["dispatch_id"] == record["dispatch_id"],
                "Command result belongs to a different process or assignment",
            )
            current["process_facts"] = result_facts
            ledger.save(state, "check_returned", node=record["node_id"], execution_id=execution_id)
    finally:
        # Reap surviving descendants before anyone may release the command resource.
        if os.name == "posix":
            try:
                header_reader.close()
            finally:
                os.killpg(os.getpid(), signal.SIGKILL)


def facts(execution_id: str, record: ExecutionReceipt) -> dict[str, object] | None:
    owner = record.get("owner")
    if owner is None:
        return None
    pid = owner["process_group"]
    require(owner["execution_id"] == execution_id and pid > 1, "Invalid command process identity")
    if windows_job.live(execution_id) if owner["platform"] == "nt" else group_live(pid):
        return None
    result = record.get("process_facts")
    if result is None:
        return {"stages": {}, "process_group": pid}
    require(
        result["execution_id"] == execution_id and result["process_group"] == pid,
        "Invalid supervisor result identity",
    )
    return dict(result)


def main() -> None:
    """Start the private supervisor in the same Python environment as the workflow."""
    from factory.locations import Installation, resolve_project, resolve_runtime
    from factory.logging_config import diagnostic_operation
    from factory.runtime.run_journal import RunJournal

    workspace, execution_id, *binding = sys.argv[1:]
    with ExitStack() as stack:
        if binding:
            home, control, local_id, run_id = binding
            installation = Installation.installed(
                Path(home), cli_file=Path(__file__).resolve().parents[1] / "cli.py"
            )
            require_installed_interpreter(installation)
            selected = resolve_project(installation, Path(control))
            require(
                selected is not None and selected.project.local_id == local_id,
                "Check worker project binding changed",
            )
            assert selected is not None
            environment = {key: value for key, value in os.environ.items() if key != CONTROL}
            if run_id:
                from factory.database.sqlite.isolated_run_registry import Registry
                from factory.isolated_runs.project import run_directory

                require(
                    Path.cwd() == Path(workspace), "Check worker workspace differs from its cwd"
                )
                root = selected.project.checkout.root.directory
                with use_project_store(selected):
                    registry = Registry(root)
                    run = registry.get(run_id)
                    factory_id = registry.project_id()
                    directory = relative(run_directory(root, run_id), "receiver")
                protected_directory(directory, os.geteuid(), 0o077)
                selected = resolve_runtime(selected, Path(workspace), run_id)
                stack.enter_context(use_project_store(selected))
                stack.enter_context(use_project_locations(selected))
                actual = read_binding(directory)
                scope = actual.worker_scope
                require(
                    run.reserved
                    and run.resource_id == actual.workspace == workspace
                    and run.copy_grant is not None
                    and run.copy_grant.checkout == selected.workspace
                    and run.copy_grant.token == actual.copy_token
                    and run.intake == actual.intake
                    and run.config_path == actual.config_path
                    and run.mode == actual.mode
                    and actual.local_generation == launch_generation(installation)
                    and scope is not None
                    and scope.address.factory_id == factory_id
                    and scope.address.run_id == run_id
                    and scope.resource_id == workspace
                    and scope.start_attempt_id == run.start_attempt_id,
                    "Check worker receipt differs from the reserved receiver binding",
                )
                environment[CONTROL] = str(directory)
            else:
                require(
                    selected.workspace.root.directory == Path(workspace),
                    "Check worker workspace differs from its binding",
                )
                stack.enter_context(use_project_store(selected))
                stack.enter_context(use_project_locations(selected))
            stack.enter_context(use_environment(environment))
            if run_id:
                require_copy_grant(Path(workspace), actual)
        stack.enter_context(diagnostic_operation(workspace, "_check-worker"))
        supervise(RunJournal(workspace), execution_id)


if __name__ == "__main__":
    main()
