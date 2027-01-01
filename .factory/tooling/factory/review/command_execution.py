"""Run and reconcile a pinned Review command with a durable per-stage journal."""

from __future__ import annotations

import base64
import json
import os
import signal
import subprocess
import tarfile
import tempfile
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import ExitStack, contextmanager
from hashlib import file_digest, sha256
from pathlib import Path, PurePosixPath
from typing import Any, BinaryIO, Literal

from pydantic import TypeAdapter

from factory import file_reader
from factory.checks import factory_check
from factory.checks.command import literal_make_target
from factory.database.sqlite.adapter import storage_directory
from factory.git_environment import checkout_environment
from factory.review import local_snapshot, subject
from factory.review.check_receipt_contract import (
    CheckSelection,
    CheckStageResult,
    CommandProvenance,
    PreparedProvenance,
)
from factory.review.check_receipts import (
    capture_evidence,
    mode_for,
    observed_status,
    receipt_errors,
    reported_ids,
    reported_stages,
    stage_execution_id,
)
from factory.review.command_plan import CommandPlan, resolve_command
from factory.review.protocol.contracts import wire_identity
from factory.review.protocol.evidence import TOOL_RESULT
from factory.review.protocol.shapes import CommandResult, LocalSnapshot
from factory.review.retained_evidence import (
    EXCERPT_BYTES,
    BaselinePrimary,
    carry_stage,
    excerpt,
    original_stages,
    stage_paths,
)
from factory.review.retained_evidence import (
    attempt_identity as attempt_identity,
)
from factory.review.run_tool_checks import run_command
from factory.runtime.command_worker import group_live, project_check_resource
from factory.runtime.commands import verification
from factory.runtime.commands.boundary import make_for_project, run_project_process
from factory.runtime.commands.conditions import VerificationEnvironment, uses_make_checker
from factory.runtime.commands.process import ProcessResult
from factory.runtime.commands.workspace import check_workspace
from factory.runtime.workflow_core import (
    atomic_json,
    digest,
    graph_identity,
    read_json,
    relative,
    require,
    snapshot,
)

_LOCAL = TypeAdapter[LocalSnapshot](LocalSnapshot)
_PROVENANCE = TypeAdapter[CommandProvenance](CommandProvenance)


class PreparationFailed(Exception):
    """The command could not be resolved before creating a process."""


def _directory(root: Path, manifest: Mapping[str, Any], attempt_id: str) -> Path:
    review = graph_identity(manifest["review_id"])
    return storage_directory(root, f".factory/memory/review-logs/{review}/{attempt_id}")


@contextmanager
def project_checks(
    root: Path, manifest: Mapping[str, Any], key: str, request: str
) -> Iterator[Path]:
    """Hold the common resource across intent, execution and receipt acceptance."""
    with project_check_resource(root, attempt_identity(manifest, key, request)) as marker:
        yield marker


def _inputs(root: Path, plan: CommandPlan, revision: str | None) -> tuple[dict[str, str], str]:
    # Follow-up validation reloads the canonical workspace even if opened via an alias.
    root = root.resolve()
    return _plan_inputs(
        VerificationEnvironment(root), plan, revision, _candidate_inputs(root, plan.manifest)
    )


def _plan_inputs(
    environment: VerificationEnvironment,
    plan: CommandPlan,
    revision: str | None,
    candidate: dict[str, str],
) -> tuple[dict[str, str], str]:
    root = environment.root
    scope = {**candidate, **snapshot(root, plan.inputs)}
    identity: list[object] = [plan.manifest["snapshot_id"], revision, scope]
    for spec in plan.stages:
        execution = spec["execution"]
        checkout = (root / execution["cwd"]).resolve()
        launcher, prepared = subject.command_launcher(root, revision, checkout, execution["argv"])
        identity.append(environment.conditions(checkout, execution, launcher=launcher))
        if prepared is not None:
            marker = prepared / ".factory-ready.json"
            identity.append(factory_check.file_sha256(marker) if marker.is_file() else None)
        if uses_make_checker(execution):
            marker = checkout / factory_check.DEVELOPMENT_ENVIRONMENT / ".factory-ready.json"
            identity.append(factory_check.identify_subject(checkout))
            identity.append(factory_check.file_sha256(marker) if marker.is_file() else None)
    return scope, graph_identity(identity)


def _candidate_inputs(root: Path, manifest: Mapping[str, Any]) -> dict[str, str]:
    checkout = manifest.get("candidate_checkout")
    require(
        checkout is None or root.resolve() == Path(checkout).resolve(),
        "Review command checkout differs from pinned snapshot",
    )
    if manifest["mode"] == "local":
        candidate = _LOCAL.validate_python(manifest["local_snapshot"])
        require(
            local_snapshot.matches_checkout(candidate, root), "Review command candidate drifted"
        )
        visible = set(manifest["scope_files"])
        return {
            path: sides["new"]["sha256"] if sides["new"] else "DELETED"
            for path, sides in candidate["files"].items()
            if path in visible
        }
    if manifest["mode"] in {"branch", "pr"}:

        def git(*args: str) -> str:
            return subprocess.check_output(
                ["git", "--no-optional-locks", *args],
                cwd=root,
                text=True,
                env=checkout_environment(),
            ).strip()

        require(
            git("rev-parse", "--verify", "HEAD") == manifest["head_sha"]
            and not git("status", "--porcelain", "--untracked-files=no"),
            "Review command checkout drifted",
        )
        paths = manifest["scope_files"]
        links = local_snapshot.git_link_identities(root, manifest["head_sha"], paths)
        scope = {}
        for path in paths:
            current = local_snapshot.working_identity(root, path)
            if pinned := links.get(path):
                # Git can materialize a link as a regular file containing the literal target.
                require(
                    current is not None and current["sha256"] == pinned["sha256"],
                    f"Pinned Review link differs from checkout: {path}",
                )
                scope[path] = graph_identity(pinned)
            else:
                require(
                    current is None or current["mode"] != "120000",
                    f"Unexpected Review link: {path}",
                )
                scope[path] = graph_identity(current) if current else "DELETED"
        return scope
    if manifest["mode"] == "feature":
        scope = {
            path: identity["sha256"]
            if (identity := local_snapshot.working_identity(root, path))
            else "DELETED"
            for path in manifest["scope_files"]
        }
        require(scope == manifest["source_sha256"], "Review command feature inputs drifted")
        return scope
    return snapshot(root, manifest["scope_files"])


def require_check_capabilities(manifest: Mapping[str, Any], check: str | None = None) -> None:
    # All Review process routes currently use the project command sandbox.
    keys = [check] if check is not None else [item["id"] for item in manifest["checks"]]
    for key in keys:
        plan = resolve_command(manifest, key)
        for spec in [plan.tool, *plan.stages]:
            if spec["execution"].get("runner") == "factory-check":
                raise ValueError(
                    f"CHECK_CAPABILITY_UNAVAILABLE: {spec['id']} in {spec['execution']['cwd']} "
                    "runs the full Factory checker, which requires loopback sockets and "
                    "process signals denied by the Review command sandbox. "
                    "This required check needs a qualified execution environment."
                )


def require_followup_selector(spec: dict[str, Any], expected: str) -> None:
    execution = spec["execution"]
    if target := literal_make_target(execution):
        registered = (PurePosixPath(execution["cwd"]) / target).as_posix()
        require(
            "::" in registered and verification.test_id_matches(expected, registered),
            "Registered command does not select the exact requested Review test",
        )
    else:
        require(
            expected in execution["argv"],
            "Registered command does not select the exact requested Review test",
        )


def _skipped(spec: dict[str, Any], attempt: str, reason: str) -> CheckStageResult:
    stage = stage_execution_id(attempt, spec["id"])
    return {
        "id": spec["id"],
        "execution_id": stage,
        "status": "NOT_RUN",
        "launched": False,
        "command_index": None,
        "reason": reason,
        "selection": None,
        "observations": reported_stages([], reported_ids(spec), stage, reason),
        "log_hashes": {},
    }


def _log_hash(path: Path) -> str:
    with file_reader.open_binary(path) as stream:
        return file_digest(stream, "sha256").hexdigest()


def _matches_logs(result: Mapping[str, Any]) -> bool:
    try:
        return (
            all(
                _log_hash(Path(result["commands"][stage["command_index"]][key])) == digest
                for stage in result["stages"]
                for key, digest in stage["log_hashes"].items()
            )
            and all(
                verification.filtered_report_current(Path(command["stdout_path"]))
                for stage in result["stages"]
                if stage["status"] in {"PASS", "FAIL"} and stage["command_index"] is not None
                if (command := result["commands"][stage["command_index"]])["argv"][:2]
                == ["make", "test"]
                and stage.get("selection")
                and stage["selection"]["mode"] == "filtered"
            )
            and all(
                _log_hash(Path(provenance["report_path"])) == provenance["report_sha256"]
                for stage in result["stages"]
                if (provenance := stage.get("provenance")) and "report_path" in provenance
            )
        )
    except OSError, KeyError, IndexError, TypeError:
        return False


def _run_filtered_stage(
    root: Path,
    cwd: Path,
    spec: dict[str, Any],
    log_dir: Path,
    started: Callable[[int], None],
) -> tuple[CommandResult, CheckSelection | None, list[verification.Verification]]:
    log_dir.mkdir(parents=True, exist_ok=True)
    stdout, stderr = log_dir / "stdout.log", log_dir / "stderr.log"
    execution = spec["execution"]
    timeout = execution["timeout_seconds"]

    def launch(argv: list[str], env: dict[str, str], reports: Path) -> ProcessResult:
        return run_project_process(
            {"argv": argv, "cwd": str(cwd), "timeout_seconds": timeout},
            cwd,
            stdout,
            started,
            stderr=stderr,
            env=env,
            project_root=root,
            writable=(reports,),
        )

    process, selection, observations = verification.run_filtered_make(
        execution,
        cwd,
        stdout,
        launch,
        resolve_make=lambda env: make_for_project(root, cwd, env),
        retain=factory_check.retain_report,
    )
    for log in (stdout, stderr):
        if not log.exists():
            log.touch()
    with file_reader.open_binary(stdout) as stream:
        out, out_truncated = excerpt(stream.read(EXCERPT_BYTES + 1))
    with file_reader.open_binary(stderr) as stream:
        err, err_truncated = excerpt(stream.read(EXCERPT_BYTES + 1))
    return (
        {
            **process,
            "argv": execution["argv"],
            "cwd": execution["cwd"],
            "timeout_seconds": timeout,
            "stdout_path": str(stdout),
            "stderr_path": str(stderr),
            "stdout_excerpt": out,
            "stderr_excerpt": err,
            "stdout_truncated": out_truncated,
            "stderr_truncated": err_truncated,
        },
        selection,
        observations,
    )


def _require_process_exit(pid: int | None) -> None:
    if os.name == "posix" and pid is not None and group_live(pid):
        try:
            os.killpg(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        raise ValueError("Command left a process group; reconcile the original attempt")


def _physical_stage(
    root: Path,
    plan: CommandPlan,
    revision: str | None,
    state: dict[str, Any],
    journal: Path,
    spec: dict[str, Any],
    *,
    prepared_provenance: PreparedProvenance | None = None,
    baseline_runtime: Path | None = None,
    baseline_revision: str | None = None,
    report_output: Path | None = None,
    exported_files: set[str] | None = None,
) -> tuple[CheckStageResult, CommandResult]:
    scope, current_hash = _inputs(root, plan, revision)
    require(state["input_hash"] == current_hash, "Review command inputs drifted before launch")
    execution = spec["execution"]
    argv, cwd = execution["argv"], execution["cwd"]
    directory = (root if cwd == "." else relative(root, cwd)).resolve()
    stage_id = stage_execution_id(state["attempt_id"], spec["id"])
    launched_at: float | None = None

    def started(pid: int) -> None:
        nonlocal launched_at
        launched_at = time.time()
        state["pending"]["pid"] = pid
        atomic_json(journal, state)

    provenance: PreparedProvenance = {**(prepared_provenance or {})}
    trusted_checker = execution.get("runner") == "factory-check"
    report_dir = report_output or journal.parent / stage_id / "factory-check"
    report_path = report_dir / "result.json"
    filtered = verification.is_filtered_make(execution)
    state["pending"] = {"id": stage_id, "pid": None}
    atomic_json(journal, state)
    with ExitStack() as stack:
        workspace = None
        if filtered:
            result, selection, observed = _run_filtered_stage(
                root, directory, spec, journal.parent / stage_id, started
            )
        else:
            try:
                workspace = stack.enter_context(
                    check_workspace(
                        root,
                        directory,
                        execution.get("sandbox"),
                        scope,
                        exported_files=exported_files,
                    )
                )
                if trusted_checker:
                    accepted = baseline_revision if baseline_runtime else revision
                    if accepted is None:
                        raise ValueError("Factory check requires an accepted Git revision")
                    if report_dir.exists():
                        raise ValueError("Factory check report directory already exists")
                    temporary_reports = Path(
                        stack.enter_context(
                            tempfile.TemporaryDirectory(prefix="factory-review-check-")
                        )
                    ).resolve()
                    effective = stack.enter_context(
                        subject.factory_check_arguments(
                            root,
                            cwd,
                            accepted,
                            temporary_reports,
                            provenance,
                            baseline_runtime=baseline_runtime,
                        )
                    )
                else:
                    effective = stack.enter_context(
                        subject.command_arguments(
                            revision, argv, cwd, metadata=provenance, selection_mode=mode_for(spec)
                        )
                    )
            except (OSError, ValueError, subprocess.SubprocessError, tarfile.TarError) as exc:
                raise PreparationFailed(str(exc)) from exc
            start = time.time()
            result = run_command(
                effective,
                str(workspace.cwd if workspace else directory),
                execution["timeout_seconds"],
                log_dir=journal.parent / stage_id,
                on_started=started,
                declaration_cwd=cwd,
                env=factory_check.make_environment() if trusted_checker else None,
                project_root=root,
                writable=(temporary_reports,) if trusted_checker else (),
                sandbox=execution.get("sandbox"),
                workspace=workspace,
            )
            if trusted_checker:
                try:
                    factory_check.retain_report(temporary_reports, report_dir)
                except (OSError, ValueError) as exc:
                    result["error"] = (
                        result["error"] or f"Could not retain factory check report: {exc}"
                    )
        ended_at = time.time()
        pid = state["pending"]["pid"]
        _require_process_exit(pid)
        result["argv"] = argv
        logs = [Path(result[name]) for name in ("stdout_path", "stderr_path")]
        report_error = None
        if trusted_checker:
            observed, report_error = _checker_observations(
                report_path, directory, provenance, result
            )
            selection = None
        elif not filtered:
            selection, observed = capture_evidence(
                logs, workspace.cwd if workspace else directory, start, result["exit_code"], spec
            )
    observations = reported_stages(
        observed,
        reported_ids(spec),
        stage_id,
        "command stopped before reported stage" if result["exit_code"] else None,
    )
    status, reason = observed_status(
        spec, scope, result["exit_code"], result.get("error"), selection, observations
    )
    if report_error:
        status, reason = "BLOCKED", report_error
    try:
        _, after_hash = _inputs(root, plan, revision)
    except OSError, ValueError:
        after_hash = None
    if current_hash != after_hash:
        status, reason = "BLOCKED", "Review command inputs drifted during execution"
    verified_provenance = _PROVENANCE.validate_python(provenance) if provenance else None
    if verified_provenance:
        from factory.source_digest import source_digest

        if verified_provenance["subject_sha256"] != source_digest(
            Path(verified_provenance["subject"])
        ):
            status, reason = "BLOCKED", "Checked subject changed during execution"
    stage: CheckStageResult = {
        "id": spec["id"],
        "execution_id": stage_id,
        "status": status,
        "launched": pid is not None,
        "command_index": len(state["commands"]),
        "reason": reason,
        "selection": selection,
        "observations": observations,
        "log_hashes": {"stdout_path": _log_hash(logs[0]), "stderr_path": _log_hash(logs[1])},
    }
    if launched_at is not None and launched_at <= ended_at:
        stage["timing"] = {"start": launched_at, "end": ended_at}
    if verified_provenance:
        stage["provenance"] = verified_provenance
    return stage, result


def _checker_observations(
    path: Path, checkout: Path, metadata: PreparedProvenance, result: CommandResult
) -> tuple[list[verification.Verification], str | None]:
    exit_code = result["exit_code"]
    if exit_code is None or exit_code < 0:
        return [], None
    try:
        report, digest = factory_check.read_report(
            path,
            checkout,
            {
                "source_sha256": metadata["subject_sha256"],
                "delivery_entries_sha256": metadata["delivery_entries_sha256"],
                "makefile_sha256": metadata["makefile_sha256"],
                "devtools_sha256": metadata["devtools_sha256"],
                "installed_tests_sha256": metadata["installed_tests_sha256"],
                "integration_tests_sha256": metadata["integration_tests_sha256"],
            },
            metadata["stages"],
            exit_code,
        )
        if (
            Path(report["executable"]).resolve() != Path(metadata["runtime"])
            or factory_check.file_sha256(Path(metadata["runtime"])) != metadata["runtime_sha256"]
        ):
            raise ValueError("Factory check report differs from the prepared Python runtime")
    except (OSError, ValueError) as exc:
        return [], f"Factory check report could not be verified: {exc}"
    metadata.update({"report_path": str(path), "report_sha256": digest})
    return verification.factory_check_observations(report), None


def _publish(
    manifest: Mapping[str, Any], state: dict[str, Any], journal: Path, marker: Path
) -> dict[str, Any]:
    result = {
        **wire_identity(manifest),
        "tool_id": state["tool_id"],
        "attempt_id": state["attempt_id"],
        "plan_hash": state["plan_hash"],
        "input_hash": state["input_hash"],
        "status": next(
            (stage["status"] for stage in state["stages"] if stage["status"] != "PASS"), "PASS"
        ),
        "stages": state["stages"],
        "commands": state["commands"],
    }
    result = dict(TOOL_RESULT.validate_python(result))
    errors = receipt_errors(manifest, result)
    require(not errors, "Invalid Review command receipt: " + "; ".join(errors))
    require(_matches_logs(result), "Review command logs are unavailable or changed")
    state["result"] = result
    atomic_json(journal, state)
    if marker.is_file() and read_json(marker).get("owner") == state["attempt_id"]:
        marker.unlink()
    return result


def _prior_stages(
    root: Path, manifest: Mapping[str, Any], state: dict[str, Any], prior: Mapping[str, Any] | None
) -> dict[str, tuple[CheckStageResult, CommandResult]]:
    if (
        not prior
        or prior.get("status") != "BLOCKED"
        or prior.get("tool_id") != state["tool_id"]
        or prior.get("snapshot_id") != manifest.get("snapshot_id")
        or prior.get("input_hash") != state["input_hash"]
        or receipt_errors(manifest, prior)
        or not _matches_logs(prior)
    ):
        return {}
    journal = _directory(root, manifest, prior["attempt_id"]) / "journal.json"
    if not journal.is_file() or read_json(journal).get("result") != prior:
        return {}
    return {
        stage["id"]: (stage, prior["commands"][stage["command_index"]])
        for stage in prior["stages"]
        if stage["status"] == "PASS"
    }


def _new_state(root: Path, plan: CommandPlan, attempt: str, revision: str | None) -> dict[str, Any]:
    return {
        "attempt_id": attempt,
        "tool_id": plan.tool["id"],
        "plan_hash": plan.digest,
        "input_hash": _inputs(root, plan, revision)[1],
        "stages": [],
        "commands": [],
        "pending": None,
    }


def run_check(
    root: Path,
    manifest: Mapping[str, Any],
    key: str,
    request: str,
    *,
    revision: str | None = None,
    prior: Mapping[str, Any] | None = None,
    marker: Path,
) -> dict[str, Any]:
    """Execute once under the resource lock, or return the existing original result."""
    attempt = attempt_identity(manifest, key, request)
    journal = _directory(root, manifest, attempt) / "journal.json"
    if journal.is_file():
        state = read_json(journal)
        if result := state.get("result"):
            recovered = validate_receipt(manifest, key, request, result)
            if marker.is_file() and read_json(marker).get("owner") == attempt:
                marker.unlink()
            return recovered
        raise ValueError("Original command attempt has unknown outcome; reconcile it before retry")
    plan = resolve_command(manifest, key)
    state = _new_state(root, plan, attempt, revision)
    prior_stages = _prior_stages(root, manifest, state, prior)
    atomic_json(journal, state)
    atomic_json(marker, {"kind": "review", "owner": attempt, "journal": str(journal)})
    for spec in plan.stages:
        if state["stages"] and (previous := state["stages"][-1])["status"] != "PASS":
            state["stages"].append(
                _skipped(spec, attempt, f"Prior stage {previous['id']} has no PASS")
            )
            continue
        if prior_stage := prior_stages.get(spec["id"]):
            prior_result, command = prior_stage
            stage = carry_stage(prior_result, attempt, len(state["commands"]))
        else:
            try:
                stage, command = _physical_stage(root, plan, revision, state, journal, spec)
            except PreparationFailed as exc:
                return _reconcile_stopped(
                    manifest, state, journal, marker, str(exc), preparation=True
                )
        state["stages"].append(stage)
        state["commands"].append(command)
        state["pending"] = None
        atomic_json(journal, state)
    return _publish(manifest, state, journal, marker)


def validate_receipt(
    manifest: Mapping[str, Any], key: str, request: str, result: Mapping[str, Any]
) -> dict[str, Any]:
    require(
        result.get("tool_id") == key
        and result.get("attempt_id") == attempt_identity(manifest, key, request)
        and all(result.get(field) == value for field, value in wire_identity(manifest).items()),
        "Review receipt does not belong to the original attempt",
    )
    validated = TOOL_RESULT.validate_python(result)
    errors = receipt_errors(manifest, validated)
    require(not errors and _matches_logs(validated), "Review receipt is unavailable or invalid")
    return dict(validated)


def stale_evidence(
    root: Path,
    manifest: Mapping[str, Any],
    revision: str | None,
    results: Mapping[str, Mapping[str, Any]],
) -> dict[str, str]:
    """Check the physical evidence needed for *new* work. Audit one checkout per decision."""
    if not results:
        return {}
    root = root.resolve()
    candidate = _candidate_inputs(root, manifest)
    environment = VerificationEnvironment(root)
    issues = {}
    for key, result in results.items():
        if not _matches_logs(result):
            issues[key] = f"tool {key}: command logs or reports are missing or changed"
            continue
        try:
            _, current = _plan_inputs(
                environment, resolve_command(manifest, key), revision, candidate
            )
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            issues[key] = f"tool {key}: cannot verify command inputs: {exc}"
            continue
        if current != result["input_hash"]:
            issues[key] = f"tool {key}: command inputs or launch conditions changed"
    return issues


def validate_current_receipt(
    root: Path,
    manifest: Mapping[str, Any],
    key: str,
    request: str,
    revision: str | None,
    receipt: Mapping[str, Any],
) -> dict[str, Any]:
    result = validate_receipt(manifest, key, request, receipt)
    require(
        result["input_hash"] == _inputs(root, resolve_command(manifest, key), revision)[1],
        "Review command receipt belongs to different inputs",
    )
    return result


def reconcile(
    root: Path,
    manifest: Mapping[str, Any],
    key: str,
    request: str,
    *,
    stopped: str | None = None,
    revision: str | None = None,
    abandon_unstarted: bool = False,
) -> dict[str, Any] | None:
    """Recover original receipts, or record an externally confirmed stopped attempt."""
    require(not (stopped and abandon_unstarted), "Choose one Review check cessation proof")
    attempt = attempt_identity(manifest, key, request)
    journal = _directory(root, manifest, attempt) / "journal.json"
    with project_checks(root, manifest, key, request) as marker:
        state = read_json(journal) if journal.is_file() else None
        if state is not None and (result := state.get("result")):
            recovered = validate_receipt(manifest, key, request, result)
            if marker.is_file():
                marker.unlink()
            return recovered
        if (
            state is not None
            and not state.get("pending")
            and (
                len(state["stages"]) == len(resolve_command(manifest, key).stages)
                or any(stage["status"] != "PASS" for stage in state["stages"])
            )
        ):
            return _reconcile_stopped(manifest, state, journal, marker, "No further stage started")
        if abandon_unstarted:
            # The caller owns the check lock and has fenced further launch. The
            # project lock above also excludes a caller that still owns execution.
            if state is None:
                if os.path.lexists(marker) or os.path.lexists(journal.parent):
                    return None
                state = _new_state(root, resolve_command(manifest, key), attempt, revision)
            elif "pending" not in state or state["pending"] is not None:
                return None
            return _reconcile_stopped(
                manifest, state, journal, marker, "Run stopped before further Review execution"
            )
        if not stopped or not stopped.strip():
            return None
        if state is None:
            state = _new_state(root, resolve_command(manifest, key), attempt, revision)
        return _reconcile_stopped(manifest, state, journal, marker, stopped)


def _stopped_logs(stage: CheckStageResult, command: CommandResult, journal: Path) -> None:
    candidates = list((journal.parent / stage["execution_id"]).glob("command-*"))
    if len(candidates) != 1:
        return
    streams: tuple[tuple[Literal["stdout_path", "stderr_path"], str], ...] = (
        ("stdout_path", "stdout.log"),
        ("stderr_path", "stderr.log"),
    )
    for key, filename in streams:
        path = candidates[0] / filename
        if not path.is_file():
            continue
        with file_reader.open_binary(path) as stream:
            preview, truncated = excerpt(stream.read(EXCERPT_BYTES + 1))
        if key == "stdout_path":
            command["stdout_path"] = str(path)
            command["stdout_excerpt"] = preview
            command["stdout_truncated"] = truncated
        else:
            command["stderr_path"] = str(path)
            command["stderr_excerpt"] = preview
            command["stderr_truncated"] = truncated
        stage["log_hashes"][key] = _log_hash(path)


def _reconcile_stopped(
    manifest: Mapping[str, Any],
    state: dict[str, Any],
    journal: Path,
    marker: Path,
    stopped: str,
    *,
    preparation: bool = False,
) -> dict[str, Any]:
    pending = state.get("pending")
    pid = pending.get("pid") if pending else None
    require(
        pid is None or os.name != "posix" or not group_live(pid),
        "Recorded command process group is still running",
    )
    specs = resolve_command(manifest, state["tool_id"]).stages
    remaining = specs[len(state["stages"]) :]
    if remaining and all(stage["status"] == "PASS" for stage in state["stages"]):
        spec, *remaining = remaining
        execution = spec["execution"]
        reason = (
            "Command preparation failed: "
            if preparation
            else "Stopped without a confirmed exit status: "
        ) + stopped
        stage = _skipped(spec, state["attempt_id"], reason)
        stage["status"] = "BLOCKED"
        # The intent is recorded before command preparation. Only a lost launch
        # after preparation can leave the process identity unknown.
        if pending and not preparation:
            stage["launched"] = True if pid is not None else None
        stage["command_index"] = len(state["commands"])
        state["stages"].append(stage)
        command: CommandResult = {
            "argv": execution["argv"],
            "cwd": execution["cwd"],
            "timeout_seconds": execution["timeout_seconds"],
            "exit_code": None,
            "error": reason,
            "stdout_excerpt": "",
            "stderr_excerpt": "",
            "stdout_truncated": False,
            "stderr_truncated": False,
        }
        _stopped_logs(stage, command, journal)
        state["commands"].append(command)
    state["stages"].extend(
        _skipped(spec, state["attempt_id"], "Prior stage has no confirmed PASS")
        for spec in remaining
    )
    state["pending"] = None
    return _publish(manifest, state, journal, marker)


def _bounded_original(stream: BinaryIO, reserve: Callable[[int], None]) -> bytes:
    size = stream.seek(0, os.SEEK_END)
    reserve(size)
    stream.seek(0)
    body = stream.read(size + 1)
    require(len(body) == size, "Original Review evidence length changed")
    return body


def _stage_body(
    path: Path,
    expected: str | None,
    complete: bool,
    reserve: Callable[[int], None] | None = None,
) -> dict[str, Any]:
    with file_reader.open_binary(path) as stream:
        if complete:
            body = (
                stream.read()
                if reserve is None
                else _bounded_original(stream, lambda size: reserve(((size + 2) // 3) * 4 + 128))
            )
            size, actual = len(body), digest(body)
        else:
            body = stream.read(EXCERPT_BYTES)
            if reserve is not None:
                reserve(((len(body) + 2) // 3) * 4 + 128)
            size = len(body)
            checksum = sha256(body)
            while chunk := stream.read(64 * 1024):
                size += len(chunk)
                checksum.update(chunk)
            actual = checksum.hexdigest()
    require(expected is None or actual == expected, "Original Review command bytes differ")
    return {
        "bytes": base64.b64encode(body).decode("ascii"),
        "size": size,
        "sha256": actual,
        "truncated": len(body) < size,
    }


def capture_command_evidence(
    root: Path,
    receipts: list[dict[str, Any]],
    primaries: Mapping[str, BaselinePrimary],
    *,
    reserve: Callable[[int], None] | None = None,
    inspect_json: Callable[[bytes], None] | None = None,
) -> dict[str, Any]:
    """Read original command files only while the worker's protected source is available."""

    def capture_journal(path: Path) -> Any:
        if reserve is None:
            return read_json(path)
        with file_reader.open_binary(path) as stream:
            body = _bounded_original(stream, reserve)
        if inspect_json is not None:
            inspect_json(body)
        return json.loads(body)

    for receipt in receipts:
        directory = _directory(root, receipt, receipt["attempt_id"])
        journal = capture_journal(directory / "journal.json")
        require(
            journal.get("pending") is None
            and journal.get("result") == receipt
            and all(
                journal.get(field) == receipt[field]
                for field in (
                    "attempt_id",
                    "tool_id",
                    "plan_hash",
                    "input_hash",
                    "commands",
                    "stages",
                )
            ),
            "Review command journal does not contain its original complete receipt",
        )
    originals = original_stages(receipts)
    retained = {}
    for execution, original in originals.items():
        directory = _directory(root, original.receipt, original.receipt["attempt_id"]).resolve()
        streams = {}
        for name, path, expected, complete in stage_paths(original):
            require(
                path.is_absolute() and path.resolve().is_relative_to(directory / execution),
                "Review command original is outside its owning stage",
            )
            streams[name] = _stage_body(path, expected, complete, reserve)
        value = {"attempt_id": original.receipt["attempt_id"], "streams": streams}
        retained[execution] = value
    for execution, primary in primaries.items():
        receipt = primary.receipt
        directory = _directory(root, receipt, receipt["candidate_attempt_id"]).resolve()
        journal = directory / "baseline-comparison.json"
        confirmation = {key: value for key, value in receipt.items() if key != "report_ref"}
        saved = capture_journal(journal)
        require(
            primary.path == journal.with_suffix(".factory-check") / "result.json"
            and primary.path.resolve().is_relative_to(directory)
            and saved.get("result") == confirmation
            and saved.get("sha256") == graph_identity(confirmation),
            "Review baseline primary differs from the original command journal",
        )
        retained[execution] = _stage_body(primary.path, primary.sha256, True, reserve)
    return retained
