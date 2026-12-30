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

from pydantic import TypeAdapter, ValidationError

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
    ReportedStage,
)
from factory.review.command_plan import (
    command_inputs,
    mode_for,
    plan_hash,
    receipt_errors,
    registered_check,
    reported_ids,
    requires_selection,
    selection_error,
    stage_execution_id,
    stages_for,
    test_failure_error,
    test_id_matches,
)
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
from factory.runtime.commands.conditions import uses_make_checker, verification_conditions
from factory.runtime.commands.process import ProcessResult
from factory.runtime.workflow_core import (
    atomic_json,
    digest,
    graph_identity,
    read_json,
    relative,
    require,
    snapshot,
)

_SELECTION = TypeAdapter[CheckSelection](CheckSelection)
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


def _inputs(
    root: Path, manifest: Mapping[str, Any], key: str, revision: str | None
) -> tuple[dict[str, str], str]:
    # Follow-up validation reloads the canonical workspace even if opened via an alias.
    root = root.resolve()
    tool_scope = command_inputs(manifest, key)
    scope = _candidate_inputs(root, manifest)
    scope.update(snapshot(root, tool_scope))
    identity: list[object] = [manifest["snapshot_id"], revision, scope]
    for spec in stages_for(manifest, key):
        execution = spec["execution"]
        checkout = (root / execution["cwd"]).resolve()
        launcher, prepared = subject.command_launcher(root, revision, checkout, execution["argv"])
        identity.append(verification_conditions(root, checkout, execution, launcher=launcher))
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
        return {
            path: sides["new"]["sha256"] if sides["new"] else "DELETED"
            for path, sides in candidate["files"].items()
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
        for spec in [registered_check(manifest, key), *stages_for(manifest, key)]:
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
            "::" in registered and test_id_matches(expected, registered),
            "Registered command does not select the exact requested Review test",
        )
    else:
        require(
            expected in execution["argv"],
            "Registered command does not select the exact requested Review test",
        )


def _sample_selection(
    files: list[Path],
    observations: list[verification.Verification],
    spec: Mapping[str, Any],
) -> CheckSelection | None:
    if spec["execution"].get("result_format"):
        runs = [item for item in observations if item.get("complete") is not None]
        if not runs or any(
            not item["complete"] or item["scope"] != mode_for(spec) for item in runs
        ):
            return None
        completed = sum(item["counts"]["completed_test_count"] for item in runs)
        skipped = sum(item["counts"].get("skipped_test_count", 0) for item in runs)
        return {
            "mode": mode_for(spec),
            "selected": completed + skipped,
            "completed": completed,
            "skipped": skipped,
        }
    reported: CheckSelection | None = None
    marker = b"FACTORY_TEST_SELECTION "
    for path in files:
        with file_reader.open_binary(path) as stream:
            for line in stream:
                if line.startswith(marker):
                    if reported is not None:
                        return None
                    try:
                        reported = _SELECTION.validate_json(line[len(marker) :])
                    except ValidationError:
                        return None
    return reported


def _observations(
    captured: list[verification.Verification],
    expected: list[str],
    instance: str,
    reason: str | None,
) -> list[ReportedStage]:
    by_suite: dict[str, verification.Verification] = {}
    for item in captured:
        label = item["suite"]
        if label in by_suite:
            by_suite[label] = {
                **item,
                "result": "BLOCKED",
                "diagnostics": [*item["diagnostics"], "Duplicate suite result"],
            }
        else:
            by_suite[label] = item
    if "e2e" in by_suite:
        by_suite = {key: value for key, value in by_suite.items() if not key.startswith("e2e:")}
    return [
        {
            "id": label,
            "execution_id": stage_execution_id(instance, label),
            "status": by_suite[label]["result"]
            if label in by_suite
            else "NOT_RUN"
            if reason
            else "BLOCKED",
            "observation": by_suite.get(label),
        }
        for label in expected or list(by_suite)
    ]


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
        "observations": _observations([], reported_ids(spec), stage, reason),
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


def _observed_status(
    spec: dict[str, Any],
    scope: dict[str, str],
    result: CommandResult,
    selection: CheckSelection | None,
    observations: list[ReportedStage],
) -> tuple[Literal["PASS", "FAIL", "BLOCKED"], str | None]:
    if result.get("error") or result["exit_code"] is None or result["exit_code"] < 0:
        return "BLOCKED", result.get("error") or "Command stopped without a normal exit"
    if selection is not None and (selection["selected"] == 0 or selection["completed"] == 0):
        return "BLOCKED", "Zero executed tests"
    selection_required = requires_selection(spec)
    if selection_required and (error := selection_error(spec, selection, scope, observations)):
        return "BLOCKED", error
    if result["exit_code"] != 0:
        if error := test_failure_error(spec, observations):
            return "BLOCKED", error
        return "FAIL", f"Command exited {result['exit_code']}"
    if any(item["status"] != "PASS" for item in observations):
        return "BLOCKED", "Missing or inconsistent stage results"
    for item in observations:
        observation = item["observation"]
        if observation is None:
            continue
        if observation.get("complete") is False:
            return "BLOCKED", "Incomplete test execution evidence"
        if observation["suite"] == "unittest" and observation["scope"] == "unknown":
            if selection_required and selection is not None:
                observation["scope"] = selection["mode"]
        elif observation.get("complete") is True and observation["scope"] != mode_for(spec):
            return "BLOCKED", "Reported test scope differs from the pinned command mode"
    return "PASS", None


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
    manifest: Mapping[str, Any],
    revision: str | None,
    state: dict[str, Any],
    journal: Path,
    spec: dict[str, Any],
    *,
    prepared_provenance: PreparedProvenance | None = None,
    baseline_runtime: Path | None = None,
    baseline_revision: str | None = None,
    report_output: Path | None = None,
) -> tuple[CheckStageResult, CommandResult]:
    scope, current_hash = _inputs(root, manifest, state["tool_id"], revision)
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

    start = time.time()
    provenance: PreparedProvenance = {**(prepared_provenance or {})}
    trusted_checker = execution.get("runner") == "factory-check"
    report_dir = report_output or journal.parent / stage_id / "factory-check"
    report_path = report_dir / "result.json"
    filtered = verification.is_filtered_make(execution)
    state["pending"] = {"id": stage_id, "pid": None}
    atomic_json(journal, state)
    if filtered:
        result, selection, observed = _run_filtered_stage(
            root, directory, spec, journal.parent / stage_id, started
        )
    else:
        with ExitStack() as stack:
            try:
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
            result = run_command(
                effective,
                str(directory),
                execution["timeout_seconds"],
                log_dir=journal.parent / stage_id,
                on_started=started,
                declaration_cwd=cwd,
                env=factory_check.make_environment() if trusted_checker else None,
                project_root=root,
                writable=(temporary_reports,) if trusted_checker else (),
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
    if filtered:
        report_error = None
    elif trusted_checker:
        observed, report_error = _checker_observations(report_path, directory, provenance, result)
        selection = None
    else:
        result_format = execution.get("result_format")
        captured = [
            item
            for path in logs
            for item in verification.capture(
                path, directory, start, result["exit_code"], result_format=result_format
            )
        ]
        observed = [item for item in captured if item["suite"] != "unknown" or item["counts"]]
        if not observed and result_format:
            observed = [captured[0]]
        selection = _sample_selection(logs, observed, spec)
        report_error = None
    observations = _observations(
        observed,
        reported_ids(spec),
        stage_id,
        "command stopped before reported stage" if result["exit_code"] else None,
    )
    status, reason = _observed_status(spec, scope, result, selection, observations)
    if report_error:
        status, reason = "BLOCKED", report_error
    try:
        _, after_hash = _inputs(root, manifest, state["tool_id"], revision)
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
        report = factory_check.read_report(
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
        digest = _log_hash(path)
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


def _new_state(
    root: Path, manifest: Mapping[str, Any], key: str, attempt: str, revision: str | None
) -> dict[str, Any]:
    return {
        "attempt_id": attempt,
        "tool_id": key,
        "plan_hash": plan_hash(manifest, key),
        "input_hash": _inputs(root, manifest, key, revision)[1],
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
    specs = stages_for(manifest, key)
    state = _new_state(root, manifest, key, attempt, revision)
    prior_stages = _prior_stages(root, manifest, state, prior)
    atomic_json(journal, state)
    atomic_json(marker, {"kind": "review", "owner": attempt, "journal": str(journal)})
    for spec in specs:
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
                stage, command = _physical_stage(root, manifest, revision, state, journal, spec)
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
        result["input_hash"] == _inputs(root, manifest, key, revision)[1],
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
                len(state["stages"]) == len(stages_for(manifest, key))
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
                state = _new_state(root, manifest, key, attempt, revision)
            elif "pending" not in state or state["pending"] is not None:
                return None
            return _reconcile_stopped(
                manifest, state, journal, marker, "Run stopped before further Review execution"
            )
        if not stopped or not stopped.strip():
            return None
        if state is None:
            state = _new_state(root, manifest, key, attempt, revision)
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
    specs = stages_for(manifest, state["tool_id"])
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
        stage["launched"] = True if pid is not None else None if pending else False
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
