"""Execute one mutation from fresh copies and journal its physical result."""

from __future__ import annotations

import ctypes
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from hashlib import file_digest
from pathlib import Path, PurePosixPath
from typing import Any

from pydantic import TypeAdapter, ValidationError

from factory import file_reader
from factory.database.sqlite.adapter import storage_directory
from factory.processes.records import ProcessRun
from factory.review import local_snapshot, subject
from factory.review.command_execution import _sample_selection
from factory.review.command_plan import requires_selection, selection_error
from factory.review.materials import CandidateMaterial
from factory.review.protocol.contracts import valid_scope_path
from factory.review.protocol.shapes import LocalSnapshot
from factory.review.run_tool_checks import run_command
from factory.runtime.command_worker import group_live, project_check_resource
from factory.runtime.commands import verification
from factory.runtime.commands.boundary import command_conditions
from factory.runtime.workflow_core import (
    atomic_json,
    graph_identity,
    lock,
    read_json,
    relative,
    require,
)

from . import KEY, command_plan, command_spec, execution_identity, execution_inputs
from .contracts import (
    Activation,
    Assertion,
    CommandReceipt,
    CommandRef,
    CommandStatus,
    MutationReceipt,
    MutationScenario,
    Patch,
)

_LOCAL = TypeAdapter[LocalSnapshot](LocalSnapshot)
_ACTIVATION = b"FACTORY_MUTATION_ACTIVATION "
_ASSERTION = b"FACTORY_MUTATION_ASSERTION "
_PREFIX = "factory-review-mutation-"
_ISOLATED_COMMAND = """\
import os
import sys

source, copy, scratch, *argv = sys.argv[1:]
def rewrite(value):
    for separator in {os.sep, "/"}:
        value = value.replace(source + separator, copy + separator)
    if value == source or value.endswith("=" + source):
        return value[:-len(source)] + copy
    return value

environment = os.environ.copy()
for key in ("TMPDIR", "TEMP", "TMP"):
    environment[key] = scratch
environment["PWD"] = os.getcwd()
for key in ("PYTHONPATH", "PATH"):
    if key in environment:
        entries = environment[key].split(os.pathsep)
        environment[key] = os.pathsep.join(
            rewritten if key == "PYTHONPATH" or os.path.isdir(rewritten) else entry
            for entry in entries
            for rewritten in (rewrite(entry),)
        )
if argv[0] != sys.executable:
    argv[0] = rewrite(argv[0])
argv[1:] = [rewrite(value) for value in argv[1:]]
os.execvpe(argv[0], argv, environment)
"""


def _candidate(manifest: dict[str, Any], root: Path) -> None:
    if local := manifest.get("local_snapshot"):
        candidate = _LOCAL.validate_python(local)
        require(local_snapshot.matches_checkout(candidate, root), "Mutation candidate drifted")
    elif manifest["mode"] == "feature":
        identity = _identity(root, manifest["scope_files"])
        require(
            all(
                value is not None and value["sha256"] == manifest["source_sha256"][path]
                for path, value in identity.items()
            ),
            "Mutation feature sources drifted",
        )
    else:
        require(
            _git(root, "rev-parse", "--verify", "HEAD").decode().strip() == manifest["head_sha"]
            and not _git(root, "status", "--porcelain", "--untracked-files=no"),
            "Mutation branch or PR candidate drifted",
        )


def _journal(root: Path, run: ProcessRun) -> Path:
    return storage_directory(root, f".factory/memory/review-mutations/{graph_identity(run.run_id)}")


def _git(root: Path, *args: str) -> bytes:
    return subprocess.check_output(["git", "--no-optional-locks", *args], cwd=root)


def _files(root: Path, manifest: dict[str, Any]) -> list[str]:
    extras = ["--others", "--exclude-standard"] if manifest["mode"] in {"local", "feature"} else []
    paths = _git(root, "ls-files", "--cached", *extras, "-z").decode("utf-8").split("\0")
    return sorted(
        {
            path
            for path in set(paths) | set(manifest["scope_files"])
            if path and path != ".factory/memory" and not path.startswith(".factory/memory/")
        }
    )


def _allowed_copy(root: Path, name: str) -> Path:
    require(
        valid_scope_path(name)
        and name != "."
        and not any(part.casefold() == ".git" for part in PurePosixPath(name).parts),
        "Invalid path in mutation candidate",
    )
    path = root / name
    require(
        not any(parent.is_symlink() for parent in path.parents if parent.is_relative_to(root)),
        "Candidate path traverses a symlink",
    )
    if path.is_symlink():
        target = Path(os.readlink(path))
        require(
            not target.is_absolute() and path.resolve().is_relative_to(root),
            "Mutation candidate has a symlink outside the disposable tree",
        )
    return path


def _identity(root: Path, paths: list[str]) -> dict[str, Any]:
    return {
        name: blob.identity() if (blob := local_snapshot.current_blob(root, name)) else None
        for name in paths
    }


def _copy(
    root: Path,
    manifest: dict[str, Any],
    destination: Path,
    *,
    permit: Callable[[str], bool] | None = None,
) -> tuple[list[str], str]:
    def selected() -> list[str]:
        return [path for path in _files(root, manifest) if permit is None or permit(path)]

    _candidate(manifest, root)
    paths = selected()
    destination.mkdir()
    for name in paths:
        source = _allowed_copy(root, name)
        require(
            not source.is_dir() or source.is_symlink(),
            "Mutation candidate includes a Git submodule",
        )
        if blob := local_snapshot.current_blob(root, name):
            blob.write(destination / name)
    copied = _identity(destination, paths)
    require(
        copied == _identity(root, paths) and paths == selected(),
        "Mutation candidate changed while copying the exact checked workspace",
    )
    _candidate(manifest, root)
    return paths, graph_identity(copied)


def _apply(copy: Path, patch: Patch, paths: list[str]) -> None:
    raw = patch.diff.encode("utf-8")
    prior = _identity(copy, paths)
    opts = ["git", "--no-optional-locks", "apply", "--whitespace=nowarn"]
    environment = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    inspected = subprocess.run(
        [*opts, "--numstat", "-z", "-"],
        cwd=copy,
        input=raw,
        capture_output=True,
        check=False,
        env=environment,
    )
    require(inspected.returncode == 0, "Ill-formed mutation patch")
    files = [
        entry.split(b"\t", 2)[-1].decode("utf-8")
        for entry in inspected.stdout.rstrip(b"\0").split(b"\0")
    ]
    require(
        len(files) == len(set(files)) and set(files) == set(patch.paths),
        "Physical mutation patch paths differ from the checked handoff",
    )
    for name in files:
        path = _allowed_copy(copy, name)
        require(
            name in prior and path.is_file() and not path.is_symlink(),
            "A mutation modifies existing regular product files only",
        )
    applied = subprocess.run(
        [*opts, "-"], cwd=copy, input=raw, capture_output=True, check=False, env=environment
    )
    require(applied.returncode == 0, "Mutation patch does not apply to the pinned candidate")
    after = _identity(copy, paths)
    changes = {name for name in paths if prior[name] != after[name]}
    require(changes == set(files), "Mutation patch did not change exactly its declared paths")
    require(
        all(
            after[name] is not None and prior[name]["mode"] == after[name]["mode"] for name in files
        ),
        "A mutation must preserve product file kinds and modes",
    )
    require(
        _tree_files(copy) <= set(paths),
        "Mutation patch created a path outside its authorized scope",
    )


def _tree_files(root: Path) -> set[str]:
    found: set[str] = set()
    for parent, dirs, files in root.walk(follow_symlinks=False):
        found.update((parent / name).relative_to(root).as_posix() for name in files)
        found.update(
            (parent / name).relative_to(root).as_posix()
            for name in dirs
            if (parent / name).is_symlink()
        )
    return found


def _markers(
    paths: list[Path], scenario: MutationScenario, activation: bool
) -> tuple[Activation | None, list[Assertion]]:
    activations, assertions = [], []
    for path in paths:
        with file_reader.open_binary(path) as stream:
            for line in stream:
                if activation and line.startswith(_ACTIVATION):
                    try:
                        witness = Activation.model_validate_json(line[len(_ACTIVATION) :])
                    except ValidationError:
                        return None, []
                    if witness.scenario_id == scenario.id:
                        activations.append(witness)
                elif line.startswith(_ASSERTION):
                    try:
                        assertion = Assertion.model_validate_json(line[len(_ASSERTION) :])
                    except ValidationError:
                        return None, []
                    if assertion.scenario_id == scenario.id:
                        assertions.append(assertion)
    return activations[0] if len(activations) == 1 else None, assertions


def _mutant_command(
    run: ProcessRun,
    manifest: dict[str, Any],
    copy: Path,
    log_dir: Path,
    journal: Path,
    command: CommandRef,
    scenario: MutationScenario,
    lane: str,
    state: dict[str, Any],
) -> CommandReceipt:
    spec = command_spec(manifest, command)
    execution = spec["execution"]
    argv, cwd = execution["argv"], execution["cwd"]
    directory = copy if cwd == "." else relative(copy, cwd)
    scratch = copy.parent / f"{lane}-runtime"
    scratch.mkdir(exist_ok=True)
    start = time.time()
    monotonic = time.monotonic()

    def started(pid: int) -> None:
        state["child_pid"] = pid
        atomic_json(journal, state)

    with subject.command_arguments(run.subject.get("tool_revision"), argv, cwd) as effective:
        result = run_command(
            [
                sys.executable,
                "-B",
                "-c",
                _ISOLATED_COMMAND,
                run.subject["workspace"],
                str(copy),
                str(scratch),
                *effective,
            ],
            str(directory),
            execution["timeout_seconds"],
            log_dir=log_dir,
            on_started=started,
            declaration_cwd=cwd,
            project_root=Path(run.subject["workspace"]),
            writable=(scratch.resolve(),),
        )
    pid = state.pop("child_pid", None)
    if os.name == "posix" and pid is not None and group_live(pid):
        try:
            os.killpg(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        raise ValueError("Mutation command left an active process group")
    atomic_json(journal, state)
    paths = [Path(result[key]) for key in ("stdout_path", "stderr_path")]
    observations = [
        entry
        for path in paths
        for entry in verification.capture(
            path,
            directory,
            start,
            result["exit_code"],
            result_format=execution.get("result_format"),
        )
    ]
    selection = _sample_selection(paths, observations, spec)
    activation, failures = _markers(
        paths,
        scenario,
        (command.tool_id, command.stage_id)
        == (scenario.activation.tool_id, scenario.activation.stage_id),
    )
    error = result.get("error")
    code = result["exit_code"]
    outcome: CommandStatus
    if (
        error
        or code is None
        or code < 0
        or requires_selection(spec)
        and selection_error(spec, selection)
    ):
        outcome = "BLOCKED"
    elif code != 0:
        outcome = "FAIL"
    else:
        outcome = "PASS"
    hashes = []
    for path in paths:
        with file_reader.open_binary(path) as stream:
            hashes.append(file_digest(stream, "sha256").hexdigest())
    return CommandReceipt(
        **command.model_dump(),
        execution_id=execution_identity(state["attempt_id"], lane, command),
        argv=argv,
        cwd=cwd,
        timeout_seconds=execution["timeout_seconds"],
        duration_ms=(time.monotonic() - monotonic) * 1000,
        status=outcome,
        exit_code=code,
        error=error,
        selection=selection,
        activation=activation,
        target_failures=failures,
        stdout_sha256=hashes[0],
        stderr_sha256=hashes[1],
        stdout_excerpt=result["stdout_excerpt"],
        stderr_excerpt=result["stderr_excerpt"],
    )


def _lane(
    run: ProcessRun,
    manifest: dict[str, Any],
    workspace: Path,
    paths: list[str],
    journal: Path,
    lane: str,
    scenario: MutationScenario,
    state: dict[str, Any],
    receipts: list[CommandReceipt],
) -> None:
    copy = workspace / lane
    immutable = _identity(copy, paths)
    for command in command_plan(manifest, scenario):
        entry = _mutant_command(
            run, manifest, copy, workspace / "logs", journal, command, scenario, lane, state
        )
        receipts.append(entry)
        require(immutable == _identity(copy, paths), "A mutation check changed pinned files")
        if entry.status == "BLOCKED" or entry.status == "FAIL" and lane == "baseline":
            raise ValueError("Mutation baseline or test execution failed to complete")
        if entry.status == "FAIL" and not any(
            (test.tool_id, test.stage_id) == (entry.tool_id, entry.stage_id)
            and (test.test, test.assertion) == (failure.test, failure.assertion)
            and (failure.expected, failure.observed) == (scenario.expected, scenario.activated)
            for failure in entry.target_failures
            for test in scenario.tests
        ):
            raise ValueError("Mutant command failed outside the registered target assertion")


def author_access(run: ProcessRun, root: Path) -> Callable[[str], bool] | None:
    if "rules_policy" not in run.subject:
        return None
    material = CandidateMaterial(run, root)
    return lambda path: material.permits(path, "new")


def _run(
    run: ProcessRun,
    manifest: dict[str, Any],
    root: Path,
    workspace: Path,
    scenario: MutationScenario,
    patch: Patch,
    journal: Path,
    state: dict[str, Any],
) -> MutationReceipt:
    started = time.monotonic()
    baseline: list[CommandReceipt] = []
    mutant: list[CommandReceipt] = []
    error = applied = base_content = None
    pinned = run.state.facts[KEY]
    try:
        paths, base_content = _copy(root, manifest, workspace / "baseline")
        known = {
            item["result"]["base_content"]
            for attempts in pinned["attempts"].values()
            for item in attempts
            if item["result"] and item["result"]["base_content"] and not item["result"]["error"]
        }
        author = journal.parent / "author.json"
        if author.is_file():
            accepted = read_json(author)["base_content"]
            if permits := author_access(run, root):
                shown = [path for path in paths if permits(path)]
                require(
                    accepted == graph_identity(_identity(workspace / "baseline", shown)),
                    "Permitted candidate evidence changed after the mutation author received it",
                )
            else:
                known.add(accepted)
        require(
            not known or known == {base_content},
            "Physical candidate changed since another mutation execution",
        )
        content = journal.parent / "candidate.json"
        if content.is_file():
            require(
                read_json(content)["base_content"] == base_content,
                "Physical candidate changed since another mutation execution",
            )
        else:
            atomic_json(content, {"base_content": base_content})
        shutil.copytree(workspace / "baseline", workspace / "mutant", symlinks=True)
        _apply(workspace / "mutant", patch, paths)
        applied = patch.sha256
        _lane(run, manifest, workspace, paths, journal, "baseline", scenario, state, baseline)
        _lane(run, manifest, workspace, paths, journal, "mutant", scenario, state, mutant)
        require(
            _identity(root, paths) == _identity(workspace / "baseline", paths)
            and _files(root, manifest) == paths,
            "Candidate files changed during mutation execution",
        )
    except (ValueError, OSError, subprocess.CalledProcessError) as exc:
        error = str(exc) or type(exc).__name__
    return MutationReceipt(
        review_id=manifest["review_id"],
        snapshot_id=manifest["snapshot_id"],
        batch_id=pinned["batch_id"],
        finding_id=scenario.finding_id,
        scenario_id=scenario.id,
        attempt_id=state["attempt_id"],
        patch_sha256=patch.sha256,
        applied_patch_sha256=applied,
        base_content=base_content,
        conditions_sha256=graph_identity(command_conditions(root, root, sys.executable)),
        baseline=baseline,
        mutant=mutant,
        duration_ms=(time.monotonic() - started) * 1000,
        error=error,
    )


def _root(run: ProcessRun, root: Path) -> Path:
    root = root.resolve()
    require(str(root) == run.subject["workspace"], "Use the exact checked Review workspace")
    return root


def execute(
    run: ProcessRun,
    manifest: dict[str, Any],
    root: Path,
    scenario_id: str,
    attempt_id: str,
) -> dict[str, Any]:
    scenario, value, attempt = execution_inputs(run, manifest, scenario_id, attempt_id)
    if attempt["result"] is not None:
        return dict(attempt["result"])
    require(run.state.terminal is None, "Cannot start mutation execution on a closed Review")
    patch = Patch.model_validate(value)
    root = _root(run, root)
    journal = _journal(root, run) / f"{attempt_id}.json"
    with project_check_resource(root, attempt_id) as marker:
        if journal.exists():
            saved = read_json(journal)
            require(
                saved.get("result") is not None,
                "No receipt; reconcile the original mutation attempt",
            )
            _cleanup(saved.get("workspace"))
            if marker.exists():
                marker.unlink()
            return MutationReceipt.model_validate(saved["result"]).model_dump(mode="json")
        require(attempt["status"] == "running", "Reconcile the original mutation attempt")
        journal.parent.mkdir(parents=True, exist_ok=True)
        temp = _temporary_root(root)
        with tempfile.TemporaryDirectory(prefix=_PREFIX, dir=temp) as temporary:
            state = {
                "attempt_id": attempt_id,
                "scenario_id": scenario_id,
                "worker_pid": os.getpid(),
                "workspace": temporary,
                "result": None,
            }
            atomic_json(journal, state)
            atomic_json(marker, {"kind": "mutation", "owner": attempt_id})
            result = _run(run, manifest, root, Path(temporary), scenario, patch, journal, state)
            state["result"] = result.model_dump(mode="json")
            atomic_json(journal, state)
        marker.unlink()
        return result.model_dump(mode="json")


def _worker_live(pid: int) -> bool:
    if sys.platform == "win32":
        from ctypes import wintypes

        api = ctypes.WinDLL("kernel32", use_last_error=True)
        api.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        api.OpenProcess.restype = wintypes.HANDLE
        api.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        api.GetExitCodeProcess.restype = wintypes.BOOL
        api.CloseHandle.argtypes = [wintypes.HANDLE]
        handle = api.OpenProcess(0x1000, False, pid)
        if not handle:
            return ctypes.get_last_error() != 87  # ERROR_INVALID_PARAMETER: process is gone.
        try:
            code = wintypes.DWORD()
            return not api.GetExitCodeProcess(handle, ctypes.byref(code)) or code.value == 259
        finally:
            api.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    else:
        return True


def _cleanup(path: object) -> None:
    if isinstance(path, str):
        directory = Path(path)
        temp = Path(tempfile.gettempdir()).resolve()
        if directory.parent.resolve() == temp and directory.name.startswith(_PREFIX):
            if directory.is_dir() and not directory.is_symlink():
                shutil.rmtree(directory)


def _temporary_root(root: Path) -> Path:
    temp = Path(tempfile.gettempdir()).resolve()
    require(
        not temp.is_relative_to(root), "System temporary storage must lie outside the candidate"
    )
    return temp


def reconcile(
    run: ProcessRun,
    manifest: dict[str, Any],
    root: Path,
    scenario_id: str,
    attempt_id: str,
    *,
    stopped: bool = False,
) -> dict[str, Any] | None:
    _, _, attempt = execution_inputs(run, manifest, scenario_id, attempt_id)
    if attempt["result"] is not None:
        return dict(attempt["result"])
    root = _root(run, root)
    journal = _journal(root, run) / f"{attempt_id}.json"
    with project_check_resource(root, attempt_id) as marker:
        if not journal.exists():
            if stopped:
                atomic_json(journal, {"attempt_id": attempt_id, "stopped": True})
            return None
        saved = read_json(journal)
        if result := saved.get("result"):
            _cleanup(saved.get("workspace"))
            if marker.exists():
                marker.unlink()
            return MutationReceipt.model_validate(result).model_dump(mode="json")
        if stopped and not saved.get("stopped"):
            require(not _worker_live(saved["worker_pid"]), "Original mutation worker remains live")
            pid = saved.get("child_pid")
            require(
                pid is None or not (group_live(pid) if os.name == "posix" else _worker_live(pid)),
                "Original mutation command remains live",
            )
            _cleanup(saved.get("workspace"))
            if marker.exists():
                marker.unlink()
            atomic_json(journal, {"attempt_id": attempt_id, "stopped": True})
        return None


def author_copy(run: ProcessRun, manifest: dict[str, Any], root: Path) -> dict[str, Any]:
    """Materialize the author handoff in system temporary storage."""
    from . import author_packet

    packet = author_packet(run, manifest)
    root = _root(run, root)
    _candidate(manifest, root)
    journal = _journal(root, run) / "author.json"
    with lock(journal.with_suffix(".lock")):
        if journal.exists():
            saved = read_json(journal)
            path = saved.get("path")
            require(
                isinstance(path, str) and Path(path).is_dir(), "Original author copy is missing"
            )
            assert isinstance(path, str)
            return {**packet, "path": path, "base_content": saved["base_content"]}
        folder = Path(tempfile.mkdtemp(prefix=_PREFIX, dir=_temporary_root(root)))
        try:
            _, content = _copy(
                root, manifest, folder / "candidate", permit=author_access(run, root)
            )
            saved = {"path": str(folder / "candidate"), "base_content": content}
            atomic_json(journal, saved)
        except BaseException:
            _cleanup(str(folder))
            raise
        return {**packet, **saved}


def clean_author_copy(run: ProcessRun, root: Path) -> None:
    """Remove the disposable author copy after an accepted or cancelled handoff."""
    root = _root(run, root)
    journal = _journal(root, run) / "author.json"
    with lock(journal.with_suffix(".lock")):
        if journal.exists():
            saved = read_json(journal)
            if path := saved.get("path"):
                _cleanup(str(Path(path).parent))
                atomic_json(journal, {"path": None, "base_content": saved["base_content"]})
