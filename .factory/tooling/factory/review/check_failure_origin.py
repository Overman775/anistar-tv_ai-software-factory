"""Compare one verified candidate failure with the accepted Git baseline."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Literal, NotRequired

from pydantic import ConfigDict, TypeAdapter, with_config
from typing_extensions import TypedDict

from factory.git_environment import checkout_environment
from factory.review import command_execution, local_snapshot, subject
from factory.review.check_receipt_contract import (
    CheckSelection,
    CheckStageResult,
    CommandProvenance,
    PreparedProvenance,
)
from factory.review.command_plan import (
    mode_for,
    receipt_errors,
    reported_ids,
    requires_selection,
    stages_for,
)
from factory.review.protocol.contracts import identity_errors, validate_manifest
from factory.review.protocol.evidence import TOOL_RESULT
from factory.review.protocol.shapes import GitHash, LocalSnapshot
from factory.runtime.command_worker import group_live, project_check_resource
from factory.runtime.workflow_core import (
    Invalid,
    atomic_json,
    graph_identity,
    read_json,
    require,
    snapshot,
)

BaselineStatus = Literal["PASS", "FAIL", "BLOCKED", "UNAVAILABLE"]


@with_config(ConfigDict(strict=True, extra="forbid"))
class ComparisonCommand(TypedDict):
    argv: list[str]
    cwd: str
    timeout_seconds: int
    mode: Literal["full", "filtered"]
    plan_hash: str
    candidate_input_hash: str


@with_config(ConfigDict(strict=True, extra="forbid"))
class FailureComparison(TypedDict):
    review_id: str
    snapshot_id: str
    baseline_sha: GitHash
    check_id: str
    stage: str
    command: ComparisonCommand
    candidate_attempt_id: str
    candidate_stage_id: str
    candidate_exit_code: int
    candidate_selection: CheckSelection | None
    baseline_attempt_id: str
    baseline_stage_id: str | None
    baseline_status: BaselineStatus
    baseline_exit_code: int | None
    baseline_selection: CheckSelection | None
    baseline_provenance: NotRequired[CommandProvenance]
    next_action: Literal["repair_candidate", "diagnose_failure"]
    reason: str
    settled: bool


_RESULT = TypeAdapter[FailureComparison](FailureComparison)
_LOCAL = TypeAdapter[LocalSnapshot](LocalSnapshot)
_PREFIX = "factory-review-failure-baseline-"
_ENV_PWD = {"_", "SHLVL", "PWD", "OLDPWD"}
_EXCLUDED = {".factory/memory", ".factory/.venv", ".factory/.python", ".factory/.cache"}
_BASELINE_EXEC = """\
import json
import os
import sys

environment = {**os.environ, **json.loads(sys.argv[1])}
os.execvpe(sys.argv[2], sys.argv[2:], environment)
"""


def _candidate(
    root: Path,
    manifest: dict[str, Any],
    key: str,
    raw: Mapping[str, Any],
) -> tuple[FailureComparison, dict[str, Any]]:
    require(manifest.get("mode") == "local", "Failure comparison requires a local Review snapshot")
    errors = validate_manifest(manifest)
    require(not errors, "Invalid accepted Review manifest")
    result = TOOL_RESULT.validate_python(raw)
    if result["status"] != "FAIL" or result["tool_id"] != key:
        raise ValueError(
            "Failure comparison requires the mandatory command's candidate FAIL receipt"
        )
    require(
        not identity_errors(result, manifest, key),
        "Candidate receipt belongs to a different snapshot",
    )
    require(
        not receipt_errors(manifest, result),
        "Candidate receipt differs from the pinned command plan",
    )
    attempt_id = result.get("attempt_id")
    if not attempt_id:
        raise ValueError("Missing original candidate attempt ID")
    origin = command_execution._directory(root, manifest, attempt_id) / "journal.json"
    require(
        origin.is_file()
        and read_json(origin).get("result") == result
        and command_execution._matches_logs(result),
        "Candidate FAIL receipt is unavailable from its original native attempt",
    )
    stage = next(item for item in result.get("stages", []) if item["status"] == "FAIL")
    index = stage["command_index"]
    require(
        stage["launched"] is True and "reused_from" not in stage,
        "Candidate failure was not physically observed",
    )
    assert index is not None
    command = result["commands"][index]
    release = command["exit_code"]
    assert release is not None
    spec = stages_for(manifest, key)[index]
    baseline = manifest["base_sha"]
    owner = graph_identity(
        ["review-baseline", manifest["snapshot_id"], baseline, attempt_id, stage["execution_id"]]
    )
    evidence: FailureComparison = {
        "review_id": manifest["review_id"],
        "snapshot_id": manifest["snapshot_id"],
        "baseline_sha": baseline,
        "check_id": key,
        "stage": stage["id"],
        "command": {
            "argv": command["argv"],
            "cwd": command["cwd"],
            "timeout_seconds": command["timeout_seconds"],
            "mode": mode_for(spec),
            "plan_hash": result["plan_hash"],
            "candidate_input_hash": result["input_hash"],
        },
        "candidate_attempt_id": attempt_id,
        "candidate_stage_id": stage["execution_id"],
        "candidate_exit_code": release,
        "candidate_selection": stage["selection"],
        "baseline_attempt_id": owner,
        "baseline_stage_id": None,
        "baseline_status": "UNAVAILABLE",
        "baseline_exit_code": None,
        "baseline_selection": None,
        "next_action": "diagnose_failure",
        "reason": "Baseline comparison is unavailable",
        "settled": True,
    }
    return evidence, spec


def _record(
    evidence: FailureComparison, status: BaselineStatus, reason: str, *, settled: bool = True
) -> FailureComparison:
    return {**evidence, "baseline_status": status, "reason": reason, "settled": settled}


def _unavailable_reason(
    root: Path, evidence: FailureComparison, spec: dict[str, Any]
) -> str | None:
    if reported_ids(spec):
        return "The failing internal stage has no separately executable pinned command"
    if evidence["candidate_exit_code"] >= 126:
        return "The candidate exit cannot establish a normal command failure"
    path = str(root.resolve())
    if any(path in part for part in evidence["command"]["argv"]) or any(
        path in value for key, value in os.environ.items() if key not in _ENV_PWD
    ):
        return "Execution references candidate checkout paths outside its working directory"
    return None


def _git(root: Path, *args: str) -> bytes:
    return subprocess.check_output(
        ["git", "--no-optional-locks", *args],
        cwd=root,
        stderr=subprocess.PIPE,
        env=checkout_environment(),
    )


def _archive_filter(member: tarfile.TarInfo, destination: str) -> tarfile.TarInfo | None:
    name = member.name
    if any(name == path or name.startswith(path + "/") for path in _EXCLUDED):
        return None
    if ".git" in Path(name).parts:
        return None
    return tarfile.data_filter(member, destination)


def _export(root: Path, baseline: str, scratch: Path) -> Path:
    prefix = _git(root, "rev-parse", "--show-prefix").decode().strip().rstrip("/")
    tree = f"{baseline}:{prefix}" if prefix else baseline
    archive = scratch / "baseline.tar"
    _git(root, "archive", "--format=tar", "--output=" + str(archive), tree)
    checkout = scratch / "checkout"
    checkout.mkdir()
    with tarfile.open(archive) as bundle:
        bundle.extractall(checkout, filter=_archive_filter)
    archive.unlink()
    return checkout


def _baseline_manifest(
    checkout: Path,
    manifest: dict[str, Any],
    evidence: FailureComparison,
    spec: dict[str, Any],
    candidate_scope: dict[str, str],
) -> dict[str, Any]:
    local = _LOCAL.validate_python(manifest["local_snapshot"])
    stage_inputs = spec["execution"].get("inputs", [])
    baseline_inputs = snapshot(checkout, stage_inputs)
    for name, digest in baseline_inputs.items():
        sides = local["files"].get(name)
        old = sides["old"] if sides else None
        expected = (old["sha256"] if old else "DELETED") if sides else candidate_scope[name]
        require(
            digest == expected, "Declared baseline command inputs are unavailable or incomparable"
        )
    # The complete exported tree is fixed before launch; pin both changed source and stage inputs.
    paths = sorted(set(local["files"]) | set(stage_inputs))
    return {
        "mode": "feature",
        "candidate_checkout": str(checkout),
        "snapshot_id": graph_identity([evidence["baseline_sha"], evidence["baseline_attempt_id"]]),
        "scope_files": paths,
        "source_sha256": snapshot(checkout, paths),
        "checks": [spec],
    }


def _same_selection(
    root: Path,
    checkout: Path,
    candidate: CheckSelection | None,
    baseline: CheckSelection | None,
) -> bool:
    if (
        not candidate
        or not baseline
        or candidate["mode"] != baseline["mode"]
        or candidate["selected"] != baseline["selected"]
        or candidate["completed"] != baseline["completed"]
        or candidate.get("skipped", 0) != baseline.get("skipped", 0)
        or set(candidate.get("files", [])) != set(baseline.get("files", []))
    ):
        return False
    cases = candidate.get("tests", [])
    if cases:
        other = baseline.get("tests", [])
        return len(cases) == len(other) == candidate["completed"] and set(cases) == set(other)
    files = sorted(candidate.get("files", []))
    if not files:
        return False
    try:
        original = snapshot(root, files)
        return "DELETED" not in original.values() and original == snapshot(checkout, files)
    except OSError, ValueError:
        return False


def _relocate_working_environment(
    root: Path, checkout: Path, spec: dict[str, Any], *, metadata: PreparedProvenance, revision: str
) -> dict[str, Any]:
    root = root.resolve()
    execution = spec["execution"]
    try:
        targeted = subject.subject_unittest(
            execution["argv"],
            execution["cwd"],
            checkout,
            root,
            runner_tools=checkout / execution["cwd"] / ".factory/tooling",
            metadata=metadata,
            revision=revision,
            selection_mode=mode_for(spec),
        )
        if targeted is None:
            targeted = subject.subject_checker(
                execution["argv"],
                execution["cwd"],
                checkout,
                checkout,
                root,
                metadata=metadata,
                revision=revision,
            )
    except (OSError, ValueError) as exc:
        raise command_execution.PreparationFailed(str(exc)) from exc
    if targeted is not None:
        spec = {**spec, "execution": {**execution, "argv": targeted}}
    mapped = {}
    for key in ("PWD", "OLDPWD", "_"):
        if value := os.environ.get(key):
            path = Path(value)
            if path.is_absolute() and (resolved := path.resolve()).is_relative_to(root):
                mapped[key] = str(checkout / resolved.relative_to(root))
    if not mapped:
        return spec
    execution = spec["execution"]
    argv = [sys.executable, "-c", _BASELINE_EXEC, json.dumps(mapped), *execution["argv"]]
    return {**spec, "execution": {**execution, "argv": argv}}


def _observed(
    root: Path,
    checkout: Path,
    evidence: FailureComparison,
    spec: dict[str, Any],
    stage: CheckStageResult,
    exit_code: int | None,
) -> FailureComparison:
    status = stage["status"]
    assert status != "NOT_RUN"
    found: FailureComparison = {
        **evidence,
        "baseline_stage_id": stage["execution_id"],
        "baseline_status": status,
        "baseline_exit_code": exit_code,
        "baseline_selection": stage["selection"],
    }
    if provenance := stage.get("provenance"):
        found["baseline_provenance"] = provenance
    if status == "FAIL":
        return _record(
            found, status, "The same registered stage also fails on the accepted baseline"
        )
    if status == "BLOCKED" or stage["launched"] is not True:
        return _record(found, "BLOCKED", "Baseline stage did not return a verified outcome")
    if requires_selection(spec) and not _same_selection(
        root, checkout, evidence["candidate_selection"], stage["selection"]
    ):
        return _record(found, "PASS", "The green baseline does not prove the same test selection")
    return {
        **found,
        "next_action": "repair_candidate",
        "reason": "The failing candidate stage passed on the accepted baseline under comparable conditions",
    }


def _publish(journal: Path, marker: Path, result: FailureComparison) -> FailureComparison:
    confirmed = _RESULT.validate_python(result)
    atomic_json(journal, {"result": confirmed, "sha256": graph_identity(confirmed)})
    if marker.is_file() and read_json(marker).get("owner") == result["baseline_attempt_id"]:
        marker.unlink()
    return confirmed


def _resume(
    journal: Path, marker: Path, evidence: FailureComparison, stopped: str | None
) -> FailureComparison:
    state = read_json(journal)
    if raw := state.get("result"):
        result = _RESULT.validate_python(raw)
        require(
            state.get("sha256") == graph_identity(result),
            "Baseline comparison receipt hash mismatch",
        )
        require(
            all(
                result[key] == evidence[key]
                for key in (
                    "snapshot_id",
                    "candidate_stage_id",
                    "command",
                    "baseline_attempt_id",
                )
            ),
            "Baseline comparison receipt belongs to a different check",
        )
        if marker.is_file():
            marker.unlink()
        return result
    scratch = Path(state["scratch"])
    prefix = _PREFIX + evidence["baseline_attempt_id"] + "-"
    require(
        scratch.parent.resolve() == Path(tempfile.gettempdir()).resolve()
        and scratch.name.startswith(prefix),
        "Invalid baseline scratch path",
    )
    execution = scratch / "physical.json"
    reason = "Original baseline attempt has no confirmed outcome"
    pending_result = _record(evidence, "BLOCKED", reason, settled=False)
    if execution.is_file():
        pending = read_json(execution).get("pending") or {}
        pid = pending.get("pid")
        if pid is not None and os.name == "posix" and group_live(pid):
            return pending_result
        if (pid is None or os.name != "posix") and not (stopped and stopped.strip()):
            return pending_result
    elif state.get("launching") and not (stopped and stopped.strip()):
        return pending_result
    if scratch.is_dir():
        shutil.rmtree(scratch)
    return _publish(journal, marker, _record(evidence, "BLOCKED", reason))


def _run(
    root: Path,
    manifest: dict[str, Any],
    evidence: FailureComparison,
    spec: dict[str, Any],
    candidate_scope: dict[str, str],
    journal: Path,
    marker: Path,
) -> FailureComparison:
    scratch = Path(tempfile.mkdtemp(prefix=_PREFIX + evidence["baseline_attempt_id"] + "-"))
    atomic_json(journal, {"scratch": str(scratch), "launching": False})
    atomic_json(
        marker,
        {"kind": "review", "owner": evidence["baseline_attempt_id"], "journal": str(journal)},
    )
    try:
        checkout = _export(root, evidence["baseline_sha"], scratch)
        baseline = _baseline_manifest(checkout, manifest, evidence, spec, candidate_scope)
        key = evidence["stage"]
        state = {
            "tool_id": key,
            "attempt_id": evidence["baseline_attempt_id"],
            "commands": [],
            "input_hash": command_execution._inputs(checkout, baseline, key, None)[1],
        }
    except OSError, ValueError, subprocess.CalledProcessError, tarfile.TarError:
        shutil.rmtree(scratch)
        return _publish(
            journal,
            marker,
            _record(
                evidence,
                "UNAVAILABLE",
                "Accepted baseline export or declared inputs are unavailable",
            ),
        )
    atomic_json(journal, {"scratch": str(scratch), "launching": True})
    try:
        provenance: PreparedProvenance = {}
        invocation = _relocate_working_environment(
            root, checkout, spec, metadata=provenance, revision=evidence["baseline_sha"]
        )
        stage, command = command_execution._physical_stage(
            checkout,
            baseline,
            None,
            state,
            scratch / "physical.json",
            invocation,
            prepared_provenance=provenance,
        )
    except command_execution.PreparationFailed as exc:
        result = _publish(
            journal, marker, _record(evidence, "BLOCKED", f"Command preparation failed: {exc}")
        )
        shutil.rmtree(scratch)
        return result
    except OSError, ValueError:
        return _resume(journal, marker, evidence, None)
    observed = _observed(root, checkout, evidence, spec, stage, command["exit_code"])
    try:
        current_hash = command_execution._inputs(
            root, manifest, evidence["check_id"], evidence["baseline_sha"]
        )[1]
    except OSError, ValueError, subprocess.CalledProcessError:
        current_hash = None
    if current_hash != evidence["command"]["candidate_input_hash"]:
        observed = {
            **observed,
            "next_action": "diagnose_failure",
            "reason": "Candidate inputs changed during baseline comparison",
        }
    result = _publish(journal, marker, observed)
    shutil.rmtree(scratch)
    return result


def compare(
    root: Path,
    manifest: dict[str, Any],
    key: str,
    candidate: Mapping[str, Any],
    *,
    revision: str | None = None,
    stopped: str | None = None,
) -> FailureComparison:
    """Compare a native failure once while holding the common project-checks reservation."""
    evidence, spec = _candidate(root, manifest, key, candidate)
    accepted = revision or evidence["baseline_sha"]
    require(
        accepted == evidence["baseline_sha"],
        "Comparison revision differs from the accepted baseline",
    )
    local = _LOCAL.validate_python(manifest["local_snapshot"])
    require(local_snapshot.matches_checkout(local, root), "Review command candidate drifted")
    scope, candidate_hash = command_execution._inputs(root, manifest, key, accepted)
    folder = command_execution._directory(root, manifest, evidence["candidate_attempt_id"])
    journal = folder / "baseline-comparison.json"
    if candidate_hash != evidence["command"]["candidate_input_hash"]:
        if stopped and stopped.strip() and journal.is_file():
            with project_check_resource(root, evidence["baseline_attempt_id"]) as marker:
                _resume(journal, marker, evidence, stopped)
        return _record(
            evidence,
            "UNAVAILABLE",
            "Candidate command inputs or execution environment changed",
            settled=False,
        )
    if reason := _unavailable_reason(root, evidence, spec):
        return _record(evidence, "UNAVAILABLE", reason)
    try:
        with project_check_resource(root, evidence["baseline_attempt_id"]) as marker:
            # Reconfirm the candidate after acquiring the shared resource.
            current_scope, current_hash = command_execution._inputs(root, manifest, key, accepted)
            require(
                (scope, candidate_hash) == (current_scope, current_hash),
                "Candidate changed before baseline comparison",
            )
            if journal.is_file():
                return _resume(journal, marker, evidence, stopped)
            return _run(root, manifest, evidence, spec, scope, journal, marker)
    except Invalid as exc:
        if str(exc).startswith(("Ledger locked", "project-checks has an unresolved owner")):
            return _record(
                evidence,
                "BLOCKED",
                "The shared project-checks resource is held by another attempt",
                settled=False,
            )
        raise
