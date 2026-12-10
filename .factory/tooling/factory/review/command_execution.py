"""Run and reconcile a pinned Review command with a durable per-stage journal."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import tarfile
import time
from collections.abc import Iterator, Mapping
from contextlib import ExitStack, contextmanager
from hashlib import file_digest
from pathlib import Path
from typing import Any, Literal

from pydantic import TypeAdapter, ValidationError

from factory import file_reader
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
    reported_ids,
    requires_selection,
    selection_error,
    stage_execution_id,
    stages_for,
)
from factory.review.protocol.contracts import wire_identity
from factory.review.protocol.evidence import TOOL_RESULT
from factory.review.protocol.shapes import CommandResult, LocalSnapshot
from factory.review.run_tool_checks import EXCERPT_BYTES, excerpt, run_command
from factory.runtime.command_worker import group_live, project_check_resource
from factory.runtime.commands import verification
from factory.runtime.workflow_core import (
    atomic_json,
    graph_identity,
    read_json,
    relative,
    require,
    snapshot,
)

_SELECTION = TypeAdapter[CheckSelection](CheckSelection)
_LOCAL = TypeAdapter[LocalSnapshot](LocalSnapshot)
_PROVENANCE = TypeAdapter[CommandProvenance](CommandProvenance)
_MARKER = b"FACTORY_TEST_SELECTION "


class PreparationFailed(Exception):
    """The command could not be resolved before creating a process."""


def command_environment() -> dict[str, str]:
    return {
        key: value
        for key, value in os.environ.items()
        if key not in {"_", "SHLVL", "PWD", "OLDPWD", "CODEX_TOOL_CALL_ID"}
    }


def attempt_identity(manifest: Mapping[str, Any], key: str, request: str) -> str:
    return graph_identity([manifest["review_id"], manifest["snapshot_id"], key, request])


def _directory(root: Path, manifest: Mapping[str, Any], attempt_id: str) -> Path:
    review = graph_identity(manifest["review_id"])
    return relative(root, f".factory/memory/review-logs/{review}/{attempt_id}")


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
    tool_scope = command_inputs(manifest, key)
    scope = _candidate_inputs(root, manifest)
    scope.update(snapshot(root, tool_scope))
    return scope, graph_identity([manifest["snapshot_id"], revision, scope, command_environment()])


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


def _sample_selection(
    files: list[Path], observations: list[verification.Verification], spec: Mapping[str, Any]
) -> CheckSelection | None:
    reported: CheckSelection | None = None
    for path in files:
        with file_reader.open_binary(path) as stream:
            for line in stream:
                if line.startswith(_MARKER):
                    if reported is not None:
                        return None
                    try:
                        reported = _SELECTION.validate_json(line[len(_MARKER) :])
                    except ValidationError:
                        return None
    if reported is not None:
        return reported
    runs = [
        item
        for item in observations
        if "completed_test_count" in item["counts"]
        and (item["suite"] != "unknown" or not spec["execution"].get("result_format"))
    ]
    if not runs:
        return None
    scopes = {item["scope"] for item in runs}
    if scopes - {mode_for(spec), "unknown"}:
        return None
    completed = sum(item["counts"]["completed_test_count"] for item in runs)
    skipped = sum(item["counts"].get("skipped_test_count", 0) for item in runs)
    return {
        "mode": mode_for(spec),
        "selected": completed + skipped,
        "completed": completed,
        "skipped": skipped,
    }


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
        return all(
            _log_hash(Path(result["commands"][stage["command_index"]][key])) == digest
            for stage in result["stages"]
            for key, digest in stage["log_hashes"].items()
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
    if result["exit_code"] != 0:
        return "FAIL", f"Command exited {result['exit_code']}"
    if requires_selection(spec) and (error := selection_error(spec, selection)):
        return "BLOCKED", error
    if (
        selection is not None
        and spec["execution"].get("selection_files")
        and any(scope.get(path) in {None, "DELETED"} for path in selection.get("files", []))
    ):
        return "BLOCKED", "Executed test files are missing from pinned command inputs"
    if any(item["status"] != "PASS" for item in observations):
        return "BLOCKED", "Missing or inconsistent stage results"
    for item in observations:
        observation = item["observation"]
        if observation is not None and observation.get("complete") is False:
            return "BLOCKED", "Incomplete test execution evidence"
        if (
            observation is not None
            and observation.get("complete") is True
            and observation["scope"] != mode_for(spec)
        ):
            return "BLOCKED", "Reported test scope differs from the pinned command mode"
    return "PASS", None


def _physical_stage(
    root: Path,
    manifest: Mapping[str, Any],
    revision: str | None,
    state: dict[str, Any],
    journal: Path,
    spec: dict[str, Any],
    *,
    prepared_provenance: PreparedProvenance | None = None,
) -> tuple[CheckStageResult, CommandResult]:
    scope, current_hash = _inputs(root, manifest, state["tool_id"], revision)
    require(state["input_hash"] == current_hash, "Review command inputs drifted before launch")
    execution = spec["execution"]
    argv, cwd = execution["argv"], execution["cwd"]
    directory = root if cwd == "." else relative(root, cwd)
    stage_id = stage_execution_id(state["attempt_id"], spec["id"])

    def started(pid: int) -> None:
        state["pending"]["pid"] = pid
        atomic_json(journal, state)

    start = time.time()
    provenance: PreparedProvenance = {**(prepared_provenance or {})}
    with ExitStack() as stack:
        try:
            effective = stack.enter_context(
                subject.command_arguments(
                    revision, argv, cwd, metadata=provenance, selection_mode=mode_for(spec)
                )
            )
            verified_provenance = _PROVENANCE.validate_python(provenance) if provenance else None
        except (OSError, ValueError, subprocess.SubprocessError, tarfile.TarError) as exc:
            raise PreparationFailed(str(exc)) from exc
        state["pending"] = {"id": stage_id, "pid": None}
        atomic_json(journal, state)
        result = run_command(
            effective,
            str(directory),
            execution["timeout_seconds"],
            log_dir=journal.parent / stage_id,
            on_started=started,
            declaration_cwd=cwd,
        )
    pid = state["pending"]["pid"]
    if os.name == "posix" and pid is not None and group_live(pid):
        try:
            os.killpg(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        raise ValueError("Command left a process group; reconcile the original attempt")
    result["argv"] = argv
    logs = [Path(result[name]) for name in ("stdout_path", "stderr_path")]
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
    observations = _observations(
        observed,
        reported_ids(spec),
        stage_id,
        "command stopped before reported stage" if result["exit_code"] else None,
    )
    status, reason = _observed_status(spec, scope, result, selection, observations)
    try:
        _, after_hash = _inputs(root, manifest, state["tool_id"], revision)
    except OSError, ValueError:
        after_hash = None
    if current_hash != after_hash:
        status, reason = "BLOCKED", "Review command inputs drifted during execution"
    if verified_provenance:
        from factory.source_digest import source_digest

        if verified_provenance["subject_sha256"] != source_digest(
            Path(verified_provenance["subject"])
        ):
            status, reason = "BLOCKED", "Checked subject changed during execution"
        if verified_provenance["kind"] == "checker" and "--json" in effective:
            try:
                report = json.loads(file_reader.read_text(logs[0], encoding="utf-8"))
                if (
                    Path(report["source"]).resolve() != Path(verified_provenance["subject"])
                    or report["source_sha256"] != verified_provenance["subject_sha256"]
                    or report["source_unchanged"] is not True
                ):
                    status, reason = "BLOCKED", "Checker did not confirm the pinned subject"
            except OSError, ValueError, KeyError, TypeError:
                status, reason = "BLOCKED", "Checker did not provide verifiable subject evidence"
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
    if verified_provenance:
        stage["provenance"] = verified_provenance
    return stage, result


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


def _carry(stage: CheckStageResult, attempt_id: str, index: int) -> CheckStageResult:
    new = stage_execution_id(attempt_id, stage["id"])
    return {
        **stage,
        "execution_id": new,
        "launched": False,
        "command_index": index,
        "reused_from": stage.get("reused_from", stage["execution_id"]),
        "observations": [
            {**item, "execution_id": stage_execution_id(new, item["id"])}
            for item in stage["observations"]
        ],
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
            stage = _carry(prior_result, attempt, len(state["commands"]))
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


def reconcile(
    root: Path,
    manifest: Mapping[str, Any],
    key: str,
    request: str,
    *,
    stopped: str | None = None,
    revision: str | None = None,
) -> dict[str, Any] | None:
    """Recover original receipts, or record an externally confirmed stopped attempt."""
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
