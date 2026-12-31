"""Validate private Review command evidence without accessing the working tree."""

import base64
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, NotRequired, TypedDict

from pydantic import ConfigDict, TypeAdapter, with_config

from factory.processes.records import ProcessRun, ProcessState, command_identity
from factory.project.contracts import Hash, Nonblank
from factory.review.check_receipt_contract import (
    CheckSelection,
    CheckStageResult,
    CommandProvenance,
)
from factory.review.check_receipts import mode_for, receipt_errors, stage_execution_id
from factory.review.command_plan import resolve_command
from factory.review.protocol.contracts import wire_identity
from factory.review.protocol.shapes import CommandResult, CompletedTool, GitHash
from factory.review.report_versions import versioned_report
from factory.runtime.workflow_core import digest, graph_identity, require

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
    candidate_provenance: NotRequired[CommandProvenance]
    baseline_attempt_id: str
    baseline_stage_id: str | None
    baseline_status: BaselineStatus
    baseline_exit_code: int | None
    baseline_selection: CheckSelection | None
    baseline_provenance: NotRequired[CommandProvenance]
    next_action: Literal["repair_candidate", "diagnose_failure"]
    reason: str
    settled: bool


BASELINE_RESULT = TypeAdapter[FailureComparison](FailureComparison)


def baseline_attempt_identity(snapshot: str, baseline: str, attempt: str, stage: str) -> str:
    return graph_identity(["review-baseline", snapshot, baseline, attempt, stage])


EXCERPT_BYTES = 24 * 1024


def excerpt(value: bytes) -> tuple[str, bool]:
    return value[:EXCERPT_BYTES].decode("utf-8", errors="replace"), len(value) > EXCERPT_BYTES


def attempt_identity(manifest: Mapping[str, Any], key: str, request: str) -> str:
    return graph_identity([manifest["review_id"], manifest["snapshot_id"], key, request])


def carry_stage(stage: CheckStageResult, attempt_id: str, index: int) -> CheckStageResult:
    new = stage_execution_id(attempt_id, stage["id"])
    stage = stage.copy()
    stage.pop("timing", None)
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


@dataclass(frozen=True)
class OriginalStage:
    stage: CheckStageResult
    command: CommandResult
    receipt: dict[str, Any]


@dataclass(frozen=True)
class BaselinePrimary:
    path: Path
    sha256: str
    receipt: dict[str, Any]


@with_config(ConfigDict(strict=True, extra="forbid"))
class CheckReservation(TypedDict):
    request: Nonblank
    attempt: int


@with_config(ConfigDict(strict=True, extra="forbid"))
class FollowupReservation(TypedDict):
    request: Nonblank
    check: Nonblank
    owner: Nonblank


@with_config(ConfigDict(strict=True, extra="forbid"))
class ReconciliationIdentity(TypedDict):
    request_id: Nonblank
    command: Hash


@with_config(ConfigDict(strict=True, extra="forbid"))
class UnavailableBaseline(TypedDict):
    check_id: Nonblank
    candidate_attempt_id: Hash
    baseline_status: Literal["UNAVAILABLE"]
    next_action: Literal["diagnose_failure"]
    reason: Nonblank
    settled: Literal[True]


class CommandFacts(TypedDict, total=False):
    checks: dict[str, list[CompletedTool]]
    executing: dict[str, CheckReservation]
    check_reconciliations: dict[str, CompletedTool]
    check_reconciliation_transitions: dict[str, ReconciliationIdentity]
    followup_receipts: dict[str, CompletedTool]
    followup_executing: dict[str, FollowupReservation]
    check_failure_origins: dict[str, dict[str, Any]]
    cycle_questions: dict[str, dict[str, Any]]


_FACTS = TypeAdapter[CommandFacts](CommandFacts)
_UNAVAILABLE_BASELINE = TypeAdapter[UnavailableBaseline](UnavailableBaseline)
_SETTLEMENT_EVENTS = {"check", "reconcile-check", "followup-check", "diagnose-check"}
_RESERVATION_EVENTS = {"reserve-check", "reserve-followup"}


def command_facts(state: ProcessState) -> CommandFacts:
    return _FACTS.validate_python(
        {name: state.facts[name] for name in CommandFacts.__annotations__ if name in state.facts}
    )


def _changes[T](
    previous: Mapping[str, T], current: Mapping[str, T]
) -> tuple[dict[str, T], dict[str, T]]:
    require(
        all(previous[key] == current[key] for key in previous.keys() & current.keys()),
        "Review command facts were overwritten",
    )
    return (
        {key: previous[key] for key in previous.keys() - current.keys()},
        {key: current[key] for key in current.keys() - previous.keys()},
    )


def _new_facts[T](previous: Mapping[str, T], current: Mapping[str, T]) -> dict[str, T]:
    removed, added = _changes(previous, current)
    require(not removed, "Review command facts were removed")
    return added


def _check_appends(
    previous: Mapping[str, list[CompletedTool]], current: Mapping[str, list[CompletedTool]]
) -> dict[str, CompletedTool]:
    require(previous.keys() <= current.keys(), "Review check receipts were removed")
    appended = {}
    for key, receipts in current.items():
        prior = previous.get(key, [])
        require(
            receipts[: len(prior)] == prior and len(receipts) <= len(prior) + 1,
            "Review check receipt history differs from the previous state",
        )
        if len(receipts) > len(prior):
            appended[key] = receipts[-1]
    return appended


def _command_receipt(
    manifest: dict[str, Any], key: str, original_request: str, result: CompletedTool
) -> dict[str, Any]:
    value: dict[str, Any] = dict(result)
    require(
        value["tool_id"] == key
        and value.get("attempt_id") == attempt_identity(manifest, key, original_request)
        and all(value.get(field) == item for field, item in wire_identity(manifest).items()),
        "Review command differs from its reserved attempt",
    )
    errors = receipt_errors(manifest, value)
    require(not errors, "Invalid archived Review command receipt: " + "; ".join(errors))
    return value


def _diagnosis_primary(
    run: ProcessRun, before: CommandFacts, attempt: str, result: dict[str, Any]
) -> BaselinePrimary | None:
    manifest = run.subject["manifest"]
    diagnostic = result.copy()
    require(
        diagnostic.pop("report_ref", None) == versioned_report(run)[0],
        "Review diagnosis differs from its publication",
    )
    comparison = (
        BASELINE_RESULT.validate_python(diagnostic) if manifest["mode"] == "local" else None
    )
    accepted = (
        comparison if comparison is not None else _UNAVAILABLE_BASELINE.validate_python(diagnostic)
    )
    key = accepted["check_id"]
    candidate = before.get("checks", {}).get(key, [])[-1:]
    require(
        accepted["settled"]
        and accepted["candidate_attempt_id"] == attempt
        and bool(candidate)
        and candidate[0].get("attempt_id") == attempt
        and candidate[0]["status"] == "FAIL",
        "Review diagnosis differs from its failed candidate check",
    )
    if comparison is None:
        return None
    failing = next(
        (stage for stage in candidate[0].get("stages", []) if stage["status"] == "FAIL"), None
    )
    require(failing is not None, "Review diagnosis lacks its observed failed stage")
    assert failing is not None
    index = failing["command_index"]
    require(
        index is not None and index < len(candidate[0]["commands"]),
        "Missing candidate command for Review diagnosis",
    )
    assert index is not None
    original = candidate[0]["commands"][index]
    require(
        comparison["command"]
        == {
            "argv": original["argv"],
            "cwd": original["cwd"],
            "timeout_seconds": original["timeout_seconds"],
            "mode": mode_for(resolve_command(manifest, key).stages[index]),
            "plan_hash": candidate[0].get("plan_hash"),
            "candidate_input_hash": candidate[0].get("input_hash"),
        }
        and comparison["candidate_selection"] == failing["selection"]
        and comparison.get("candidate_provenance") == failing.get("provenance")
        and comparison["review_id"] == run.run_id
        and comparison["snapshot_id"] == manifest["snapshot_id"]
        and comparison["baseline_sha"] == manifest["base_sha"]
        and comparison["stage"] == failing["id"]
        and comparison["candidate_stage_id"] == failing["execution_id"]
        and comparison["candidate_exit_code"] == candidate[0]["commands"][index]["exit_code"]
        and comparison["baseline_attempt_id"]
        == baseline_attempt_identity(
            manifest["snapshot_id"], manifest["base_sha"], attempt, failing["execution_id"]
        )
        and (
            comparison["baseline_stage_id"] is None
            or comparison["baseline_stage_id"]
            == stage_execution_id(comparison["baseline_attempt_id"], comparison["stage"])
        ),
        "Review baseline differs from the original failed command",
    )
    provenance = comparison.get("baseline_provenance", {})
    candidate_provenance = failing.get("provenance")
    require(
        ("report_path" in provenance) == ("report_sha256" in provenance)
        and (
            comparison["baseline_status"] not in {"PASS", "FAIL"}
            or candidate_provenance is None
            or candidate_provenance["kind"] != "factory-check"
            or "report_path" in provenance
        ),
        "Review baseline primary requires a path and digest",
    )
    if "report_path" not in provenance:
        return None
    require(
        comparison["baseline_stage_id"] is not None, "Review baseline primary lacks an execution ID"
    )
    return BaselinePrimary(Path(provenance["report_path"]), provenance["report_sha256"], result)


def transition_evidence(
    run: ProcessRun,
    previous: CommandFacts,
    current: CommandFacts,
    event: str,
    request_id: str,
    command: str,
    result: dict[str, Any],
) -> tuple[dict[str, Any] | None, BaselinePrimary | None]:
    """Bind each new command fact to its original journal transition, even when event tags drift."""
    checks = _check_appends(previous.get("checks", {}), current.get("checks", {}))
    followups = _new_facts(
        previous.get("followup_receipts", {}), current.get("followup_receipts", {})
    )
    diagnoses = _new_facts(
        previous.get("check_failure_origins", {}), current.get("check_failure_origins", {})
    )
    reconciled = _new_facts(
        previous.get("check_reconciliations", {}), current.get("check_reconciliations", {})
    )
    identities = _new_facts(
        previous.get("check_reconciliation_transitions", {}),
        current.get("check_reconciliation_transitions", {}),
    )
    finished, reserved = _changes(previous.get("executing", {}), current.get("executing", {}))
    followup_finished, followup_reserved = _changes(
        previous.get("followup_executing", {}), current.get("followup_executing", {})
    )
    require(
        len(checks) + len(followups) + len(diagnoses) + len(reserved) + len(followup_reserved) <= 1
        and finished.keys() == checks.keys()
        and followup_finished.keys() == followups.keys()
        and reconciled.keys() == identities.keys(),
        "Review command transition has inconsistent reservation or receipt facts",
    )
    manifest = run.subject.get("manifest", {})
    if checks:
        key, receipt = next(iter(checks.items()))
        reservation = finished[key]
        original = reservation["request"]
        value = _command_receipt(manifest, key, original, receipt)
        if reconciled:
            require(
                event == "reconcile-check"
                and reconciled == {original: receipt}
                and identities == {original: {"request_id": request_id, "command": command}},
                "Review reconcile-check differs from its original transition",
            )
        else:
            require(
                event == "check"
                and request_id == "internal:review-check:" + graph_identity(original)
                and command == command_identity("check", {"check": key}),
                "Review check differs from its original transition",
            )
        require(result == value, "Review check transition result differs from its saved receipt")
        return value, None

    require(not reconciled, "Review reconciliation lacks its saved check receipt")
    if followups:
        question, receipt = next(iter(followups.items()))
        pending = followup_finished[question]
        tool, original = pending["check"], pending["request"]
        question_fact = previous.get("cycle_questions", {}).get(question)
        require(
            question_fact is not None
            and current.get("cycle_questions", {}).get(question) == question_fact,
            "Review follow-up differs from the original reserved question",
        )
        assert question_fact is not None
        test = question_fact["question"]["test_subject"]
        require(
            event == "followup-check"
            and request_id == "internal:" + original + ":result"
            and command == command_identity("followup-check", {"question": question, "check": tool})
            and test["followup_check_id"] == tool,
            "Review follow-up differs from its original transition",
        )
        value = _command_receipt(
            {**manifest, "followup_test": {tool: test["test"]}}, tool, original, receipt
        )
        require(
            result == value, "Review follow-up transition result differs from its saved receipt"
        )
        return value, None

    if diagnoses:
        attempt, diagnostic = next(iter(diagnoses.items()))
        require(
            event == "diagnose-check"
            and request_id == "internal:review-check-origin:" + attempt
            and command
            == command_identity(
                "diagnose-check", {"attempt_id": attempt, "check": diagnostic.get("check_id")}
            )
            and result == diagnostic,
            "Review diagnosis differs from its original transition",
        )
        return None, _diagnosis_primary(run, previous, attempt, diagnostic)

    if reserved:
        key, reservation = next(iter(reserved.items()))
        require(
            event == "reserve-check"
            and request_id == reservation["request"]
            and command == command_identity("reserve-check", {"check": key})
            and reservation["attempt"] == len(previous.get("checks", {}).get(key, [])) + 1
            and isinstance(result.get("owner"), str)
            and bool(result["owner"].strip())
            and result == {**reservation, "owner": result["owner"]},
            "Review check reservation differs from its original transition",
        )
    elif followup_reserved:
        question, followup = next(iter(followup_reserved.items()))
        require(
            event == "reserve-followup"
            and request_id == "internal:" + followup["request"]
            and command
            == command_identity(
                "reserve-followup", {"question": question, "check": followup["check"]}
            )
            and result == followup,
            "Review follow-up reservation differs from its original transition",
        )
    else:
        require(
            event not in (_SETTLEMENT_EVENTS | _RESERVATION_EVENTS)
            and not ({"attempt_id", "tool_id", "stages"} <= result.keys())
            and not ({"candidate_attempt_id", "baseline_status"} <= result.keys()),
            "Review command transition is missing its saved facts",
        )
    return None, None


def _filtered_original(original: OriginalStage) -> bool:
    stage = original.stage
    selection = stage["selection"]
    return (
        stage["status"] in {"PASS", "FAIL"}
        and original.command["argv"][:2] == ["make", "test"]
        and selection is not None
        and selection["mode"] == "filtered"
    )


def stage_paths(original: OriginalStage) -> Iterator[tuple[str, Path, str | None, bool]]:
    for name, sha256 in original.stage["log_hashes"].items():
        yield (
            name,
            Path(original.command[name]),
            sha256,
            name == "stdout_path" and _filtered_original(original),
        )
    if _filtered_original(original):
        log = Path(original.command["stdout_path"])
        yield "filtered-report", log.with_suffix(".filtered-make") / "result.json", None, True
    if (provenance := original.stage.get("provenance")) and "report_path" in provenance:
        yield "checker-report", Path(provenance["report_path"]), provenance["report_sha256"], True


def original_stages(receipts: Iterable[dict[str, Any]]) -> dict[str, OriginalStage]:
    originals: dict[str, OriginalStage] = {}
    for receipt in receipts:
        require(bool(receipt.get("stages")), "Review receipt has no original stage identities")
        for stage in receipt["stages"]:
            index = stage["command_index"]
            if index is None:
                continue
            command = receipt["commands"][index]
            execution = stage["execution_id"]
            if reused := stage.get("reused_from"):
                previous = originals.get(reused)
                require(
                    previous is not None
                    and previous.command == command
                    and previous.stage["status"] == "PASS"
                    and previous.receipt["status"] == "BLOCKED"
                    and all(
                        previous.receipt[key] == receipt[key]
                        for key in ("tool_id", "input_hash", "plan_hash", "snapshot_id")
                    )
                    and carry_stage(previous.stage, receipt["attempt_id"], index) == stage,
                    "Reused Review stage differs from the original execution",
                )
            else:
                require(execution not in originals, "Repeated original Review command stage")
                originals[execution] = OriginalStage(stage, command, receipt)
    return originals


def verify_command_evidence(original: OriginalStage, value: object) -> None:
    require(isinstance(value, dict), "Missing Review command originals")
    assert isinstance(value, dict)
    paths = {name: (expected, complete) for name, _, expected, complete in stage_paths(original)}
    streams = value.get("streams")
    require(
        value.get("attempt_id") == original.receipt["attempt_id"]
        and isinstance(streams, dict)
        and streams.keys() == paths.keys(),
        "Review command originals differ from the sealed stage",
    )
    assert isinstance(streams, dict)
    bodies = {}
    for name, (expected, complete) in paths.items():
        entry = streams[name]
        body = base64.b64decode(entry["bytes"], validate=True)
        size = entry["size"]
        truncated = entry["truncated"]
        require(
            type(size) is int
            and size >= 0
            and type(truncated) is bool
            and len(body) == (size if complete else min(size, EXCERPT_BYTES))
            and truncated == (len(body) < size)
            and (expected is None or expected == entry["sha256"])
            and (truncated or digest(body) == entry["sha256"]),
            "Review command original has an invalid length, digest or truncation",
        )
        if name == "stdout_path" or name == "stderr_path":
            stdout = name == "stdout_path"
            preview = (
                original.command.get("stdout_excerpt")
                if stdout
                else original.command.get("stderr_excerpt")
            )
            limited = (
                original.command["stdout_truncated"]
                if stdout
                else original.command["stderr_truncated"]
            )
            text, _ = excerpt(body)
            require(
                text == preview and (size > EXCERPT_BYTES) == limited,
                "Review command excerpt differs from the sealed receipt",
            )
        bodies[name] = body
    if _filtered_original(original):
        prefix = b"FACTORY_FILTERED_REPORT "
        require(
            [
                line.removeprefix(prefix).strip()
                for line in bodies["stdout_path"].splitlines()
                if line.startswith(prefix)
            ]
            == [digest(bodies["filtered-report"]).encode()],
            "Review filtered checker primary report differs",
        )


def verify_baseline_primary(original: BaselinePrimary, value: object) -> None:
    require(isinstance(value, dict), "Invalid retained Review baseline primary")
    assert isinstance(value, dict)
    body = base64.b64decode(value.get("bytes", ""), validate=True)
    require(
        type(value.get("size")) is int
        and value["size"] == len(body)
        and value.get("truncated") is False
        and value.get("sha256") == original.sha256
        and digest(body) == original.sha256,
        "Review baseline primary bytes differ",
    )
