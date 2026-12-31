"""Capture bounded machine evidence while command-owned artifacts are current."""

from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
import xml.etree.ElementTree as ET
from collections.abc import Callable
from datetime import datetime
from itertools import pairwise
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Literal, NotRequired
from urllib.parse import unquote, urlparse

from pydantic import ConfigDict, TypeAdapter, ValidationError, with_config
from typing_extensions import TypedDict

from factory import file_reader
from factory.checks import factory_check
from factory.checks.command import Execution, literal_make_target
from factory.checks.contracts import ExecutableCheck, TestSelection
from factory.checks.factory_check import Report, file_sha256, make_environment
from factory.runtime.commands.process import ProcessResult, exit_error

if TYPE_CHECKING:
    from factory.runtime.contracts import ExecutionReceipt


@with_config(ConfigDict(strict=True, extra="forbid"))
class Failure(TypedDict):
    name: str
    diagnostic: str
    path: NotRequired[str]
    location: NotRequired[str]
    check_id: NotRequired[str]


@with_config(ConfigDict(strict=True, extra="forbid"))
class Verification(TypedDict):
    suite: str
    scope: str
    phase: str
    result: Literal["PASS", "FAIL", "BLOCKED"]
    counts: dict[str, int]
    failures: list[Failure]
    diagnostics: list[str]
    complete: NotRequired[bool]


def selection_mode(execution: Execution) -> Literal["full", "filtered"]:
    return "filtered" if execution.get("mode") == "filtered" else "full"


def requires_selection(spec: ExecutableCheck, *, passed: bool) -> bool:
    execution = spec["execution"]
    return execution.get("selection_files", False) or (
        spec["kind"] == "tests"
        and not execution.get("stages")
        and (execution.get("mode") == "filtered" or passed)
    )


def is_filtered_make(execution: Execution) -> bool:
    return execution["argv"][:2] == ["make", "test"] and execution.get("mode") == "filtered"


def _selection_counts(selection: TestSelection) -> dict[str, int]:
    return {
        "selected": selection["selected"],
        "completed_test_count": selection["completed"],
        "skipped_test_count": selection.get("skipped", 0),
    }


def _structured_counts(
    observations: list[Verification], mode: Literal["full", "filtered"]
) -> dict[str, int]:
    tests = [item for item in observations if "complete" in item]
    if not tests or any(item["scope"] != mode or not item["complete"] for item in tests):
        return {}
    completed = sum(item["counts"].get("completed_test_count", 0) for item in tests)
    skipped = sum(item["counts"].get("skipped_test_count", 0) for item in tests)
    return {
        "selected": completed + skipped,
        "completed_test_count": completed,
        "skipped_test_count": skipped,
    }


def test_id_matches(case: str, expected: str) -> bool:
    return case == expected or (
        "[" not in expected and case.startswith(expected + "[") and case.endswith("]")
    )


def consistent_test_ids(selection: TestSelection) -> bool:
    """A summary can name a subset, but each named case consumes exactly one slot."""
    tests = selection.get("tests", [])
    skipped = selection.get("skipped_tests", [])
    return (
        len(tests) <= selection["completed"]
        and len(skipped) <= selection.get("skipped", 0)
        and len(set(tests + skipped)) == len(tests) + len(skipped)
    )


def selection_error(
    spec: ExecutableCheck,
    selection: TestSelection | None,
    before: dict[str, str],
    observations: list[Verification],
    *,
    composite_stage: bool = False,
) -> str | None:
    """Enforce the same frozen test selection contract at capture and consumption."""
    execution = spec["execution"]
    mode = selection_mode(execution)
    prefix = f"Missing valid {mode} test selection/completion evidence"
    if selection is None:
        return prefix
    if selection["mode"] != mode or execution.get("mode") == "update":
        return f"{prefix}: expected {mode} mode"
    selected, completed, skipped = (
        selection["selected"],
        selection["completed"],
        selection.get("skipped", 0),
    )
    if (
        completed <= 0
        or skipped < 0
        or selected != completed + skipped
        or (mode == "full" and (execution.get("selection_files") or composite_stage) and skipped)
    ):
        return f"{prefix}: inconsistent selected, completed or skipped counts"
    if not consistent_test_ids(selection):
        return f"{prefix}: inconsistent completed and skipped IDs"
    files = selection.get("files", [])
    if len(set(files)) != len(files) or (execution.get("selection_files") and not files):
        return f"{prefix}: expected distinct executed test files"
    omitted = sorted(path for path in files if before.get(path) in {None, "DELETED"})
    if omitted:
        return "Executed test files missing from input snapshot: " + ", ".join(omitted)
    try:
        canonical = literal_make_target(execution)
    except ValueError as exc:
        return f"{prefix}: {exc}"
    if canonical:
        target, delimiter, scenario = canonical.partition("::")
        file = (PurePosixPath(execution["cwd"]) / target).as_posix()
        if files != [file]:
            return f"{prefix}: expected the registered file {file}"
        tests = selection.get("tests", [])
        skipped_tests = selection.get("skipped_tests", [])
        if delimiter or tests or "skipped_tests" in selection:
            if len(tests) != completed:
                return f"{prefix}: expected completed IDs for {file}{delimiter}{scenario}"
            if len(skipped_tests) != skipped:
                return f"{prefix}: inconsistent completed and skipped IDs"
        all_tests = tests + skipped_tests
        if delimiter:
            target_id = f"{file}::{scenario}"
            if not all(test_id_matches(case, target_id) for case in all_tests):
                return f"{prefix}: expected completed IDs and skipped IDs matching {target_id}"
        elif any(not case.startswith(file + "::") or case == file + "::" for case in all_tests):
            return f"{prefix}: expected selected IDs in {file}"
    counts = _selection_counts(selection)
    if (
        execution.get("result_format")
        or execution.get("runner") == "factory-check"
        or (canonical and observations)
    ):
        if counts != _structured_counts(observations, mode):
            return f"{prefix}: inconsistent registered structured result"
    elif len(observations) == 1 and observations[0]["suite"] in {"unknown", "unittest"}:
        observed = observations[0]["counts"]
        if any(key in observed and observed[key] != value for key, value in counts.items()):
            return f"{mode.capitalize()} selection contradicts command test counts"
    return None


def marker_selection[T](validate: Callable[[bytes], T], *logs: Path) -> tuple[T | None, str | None]:
    """Read one record across both streams, with the consumer's wire constraints."""
    marker = b"FACTORY_TEST_SELECTION "
    record = None
    for log in logs:
        with file_reader.open_binary(log) as stream:
            for line in stream:
                if line.startswith(marker):
                    if record is not None:
                        return None, "duplicate FACTORY_TEST_SELECTION records"
                    record = line[len(marker) :]
    if record is None:
        return None, None
    try:
        return validate(record), None
    except ValidationError as exc:
        fields = ", ".join(
            dict.fromkeys(str(error["loc"][0]) for error in exc.errors() if error["loc"])
        )
        return None, "invalid " + (fields or "FACTORY_TEST_SELECTION record")


_SELECTION = TypeAdapter[TestSelection](TestSelection)


def selected_tests(
    log: Path,
    spec: ExecutableCheck,
    before: dict[str, str],
    observations: list[Verification],
    *,
    verified_selection: TestSelection | None = None,
    composite_stage: bool = False,
    stderr: Path | None = None,
) -> tuple[TestSelection | None, str | None]:
    """Read the registered producer and normalize one selection for the receipt."""
    execution = spec["execution"]
    mode = selection_mode(execution)
    if is_filtered_make(execution):
        selection = verified_selection
        detail = None if selection else "missing verified filtered Make checker result"
    elif execution.get("result_format") or execution.get("runner") == "factory-check":
        selection = observed_selection(observations, mode)
        detail = None if selection else "missing matching structured selection or completed tests"
    else:
        logs = (log,) if stderr is None else (log, stderr)
        selection, detail = marker_selection(_SELECTION.validate_json, *logs)
        if (
            selection is None
            and detail is None
            and mode == "full"
            and not execution.get("selection_files")
            and len(observations) == 1
            and observations[0]["suite"] == "unittest"
        ):
            selection = observed_selection([{**observations[0], "scope": mode}], mode)
        if selection is None and detail is None:
            detail = "missing FACTORY_TEST_SELECTION record"
    error = selection_error(spec, selection, before, observations, composite_stage=composite_stage)
    if error and detail:
        error += ": " + detail
    if error:
        # Retain parseable file facts when discovery selected a file outside the frozen inputs.
        return selection if error.startswith("Executed test files") else None, error
    if (
        selection is not None
        and len(observations) == 1
        and observations[0]["suite"] in {"unknown", "unittest"}
    ):
        observations[0]["scope"] = mode
        observations[0]["counts"].update(_selection_counts(selection))
    return selection, None


def _consistent_counts(counts: dict[str, int]) -> bool:
    """A producer may omit optional totals, but all supplied counts must agree."""
    if any(value < 0 for value in counts.values()):
        return False
    completed = counts.get("completed_test_count")
    if completed is None:
        return True
    if "selected" in counts and counts["selected"] != completed + counts.get(
        "skipped_test_count", 0
    ):
        return False
    outcomes = sum(counts.get(key, 0) for key in ("passed", "failures", "errors"))
    return outcomes == completed if "passed" in counts else outcomes <= completed


def observation_error(
    execution: Execution, observations: list[Verification], *, passed: bool
) -> str | None:
    if is_filtered_make(execution) and (
        len(observations) != 1
        or observations[0]["suite"] != "test"
        or observations[0].get("complete") is not True
    ):
        return "Filtered Make requires verified checker evidence"
    if execution.get("runner") == "factory-check" and not observations:
        return "Missing factory check stage evidence"
    if (
        not passed
        and (is_filtered_make(execution) or execution.get("runner") == "factory-check")
        and not any(item["result"] == "FAIL" for item in observations)
    ):
        return "Failed checker exit without a failing stage"
    for item in observations:
        if item["result"] == "BLOCKED" or (passed and item["result"] != "PASS"):
            return "Structured command evidence incomplete or inconsistent"
        if item["result"] == "PASS" and (
            item["failures"] or item["counts"].get("failures") or item["counts"].get("errors")
        ):
            return "Successful exit contradicts reported test failures/errors"
        if not _consistent_counts(item["counts"]):
            return "Structured command test counts are inconsistent"
        if passed and item.get("complete") is False:
            return "Incomplete test execution evidence"
        if passed and item.get("complete") is True and item["scope"] != selection_mode(execution):
            return "Reported test scope differs from the pinned command mode"
    return None


def command_description(execution: Execution) -> list[str] | str:
    return execution["argv"] or "registered stages: " + ", ".join(execution.get("stages", []))


def result_error(record: ExecutionReceipt, execution_id: str) -> str | None:
    """The same retained result binds the live run and its archived journal."""
    result = record.get("result")
    spec = record["spec"]
    if not (
        result is not None
        and "ended_at" in record
        and result["execution_id"] == execution_id
        and all(result.get(key) == value for key, value in spec.items())
        and result["command"] == command_description(spec["execution"])
        and result["cwd"] == spec["execution"]["cwd"]
        and result["evidence"] == record["output"]
        and (record["status"] == "BLOCKED" or record.get("output_hash") is not None)
    ):
        return "Check result provenance differs"
    return receipt_error(record, result["exit_code"])


def receipt_error(record: ExecutionReceipt, exit_code: int | None) -> str | None:
    """Reconcile, consume and reopen the same Implement evidence without rereading test output."""
    result = record.get("result")
    if result is not None and (
        result["result"] != record["status"]
        or (record["status"] != "BLOCKED" and record.get("error"))
    ):
        return "Runner verdict differs from the stored result or error"
    if result is not None and "reason" in result:
        if record["status"] != "BLOCKED" or result["reason"] != record.get("error"):
            return "Command block reason differs from runner evidence"
    if record["status"] == "BLOCKED":
        return None
    if problem := exit_error(exit_code):
        return problem
    passed = exit_code == 0
    if result is not None and record["status"] != ("PASS" if passed else "FAIL"):
        return "Runner verdict differs from command exit status"
    spec = record["spec"]
    observed = record.get("verification", [])
    if requires_selection(spec, passed=passed):
        if issue := selection_error(
            spec,
            record.get("selection"),
            record["files"],
            observed,
            composite_stage="composite_parent" in record and passed,
        ):
            return issue
    execution = spec["execution"]
    if (
        spec["kind"] == "tests"
        or execution.get("result_format")
        or execution.get("runner") == "factory-check"
    ):
        return observation_error(execution, observed, passed=passed)
    return None


def observed_selection(
    observations: list[Verification], mode: Literal["full", "filtered"]
) -> TestSelection | None:
    counts = _structured_counts(observations, mode)
    if not counts:
        return None
    return {
        "mode": mode,
        "selected": counts["selected"],
        "completed": counts["completed_test_count"],
        "skipped": counts["skipped_test_count"],
    }


def _filtered_make_args(execution: Execution) -> list[str]:
    target = literal_make_target(execution)
    if not target or execution.get("result_format"):
        raise ValueError("Expected an ordinary filtered Make test with a pinned TARGET")
    settings: dict[str, str] = {}
    for arg in execution["argv"][2:]:
        name, _, value = arg.partition("=")
        if name == "TARGET":
            continue
        if name in settings or not (
            name == "JOBS"
            and (value == "auto" or re.fullmatch(r"[1-9][0-9]*", value))
            or name == "DURATIONS"
            and re.fullmatch(r"[0-9]+", value)
            or name == "VERBOSE"
            and value in {"0", "1"}
        ):
            raise ValueError(f"Unsupported filtered Make argument: {arg}")
        settings[name] = value
    return ["test", f"TARGET={target}", *(f"{k}={v}" for k, v in settings.items())]


def _filtered_report_selection(stage: factory_check.StageReport, log: Path) -> TestSelection:
    selection = stage.get("selection")
    if selection is None:
        raise ValueError("Filtered Make report has no verified test selection")
    counts = stage.get("tests")
    if (
        not counts
        or not selection.get("files")
        or not selection.get("tests")
        or "skipped_tests" not in selection
        or counts
        != {
            "collected": selection["selected"],
            "executed": selection["completed"],
            "skipped": selection.get("skipped", 0),
        }
        or stage.get("exit_code") != (0 if stage["status"] == "PASS" else 1)
        or len(stage["commands"]) != 1
    ):
        raise ValueError("Filtered Make report has inconsistent test completion")
    marker, problem = marker_selection(_SELECTION.validate_json, log)
    if marker != selection:
        raise ValueError(problem or "Filtered Make marker differs from the checker report")
    return selection


def run_filtered_make(
    execution: Execution,
    cwd: Path,
    log: Path,
    launch: Callable[[list[str], dict[str, str], Path], ProcessResult],
    *,
    resolve_make: Callable[[dict[str, str]], str],
    retain: Callable[[Path, Path], None],
) -> tuple[ProcessResult, TestSelection | None, list[Verification]]:
    """Capture one parent-owned checker result for a pinned Make test invocation."""
    cwd = cwd.resolve()
    code = None
    process_error = None
    try:
        args = _filtered_make_args(execution)
        env = make_environment()
        make = resolve_make(env)
        environment = cwd / factory_check.DEVELOPMENT_ENVIRONMENT
        ready = environment / ".factory-ready.json"
        inputs = factory_check.identify_subject(cwd)
        runner = factory_check.runner_digest(cwd)
        environment_sha = file_sha256(ready)
        retained = log.with_suffix(".filtered-make")
        if retained.exists() or retained.is_symlink():
            raise ValueError("Filtered Make report directory already exists")
        with tempfile.TemporaryDirectory(prefix="factory-filtered-check-") as temporary:
            reports = Path(temporary).resolve()
            argv = [
                make,
                "--no-print-directory",
                "-f",
                str(cwd / "Makefile"),
                *args,
                f"DEV_ENV={environment}",
                f"REPORT_DIR={reports}",
            ]
            result = launch(argv, env, reports)
            code = result["exit_code"]
            process_error = result["error"]
            retain(reports, retained)
        if result["error"] or code is None or code < 0:
            return result, None, []
        report_path = retained / "result.json"
        report, digest = factory_check.read_report(report_path, cwd, inputs, ["test"], code)
        selection = _filtered_report_selection(report["stages"][0], log)
        if runner != factory_check.runner_digest(cwd) or environment_sha != file_sha256(ready):
            raise ValueError(
                "Filtered Make checker or prepared environment changed during execution"
            )
        if Path(report["executable"]) != environment / (
            "Scripts/python.exe" if os.name == "nt" else "bin/python"
        ):
            raise ValueError("Filtered Make report used a different development environment")
        with log.open("a", encoding="utf-8") as stream:
            stream.write(f"\nFACTORY_FILTERED_REPORT {digest}\n")
            stream.flush()
            os.fsync(stream.fileno())
        if not filtered_report_current(log):
            raise ValueError("Invalid or duplicate filtered Make report digest")
        observations = factory_check_observations(report)
        observations[0]["scope"] = "filtered"
        observations[0]["complete"] = True
        prefix = PurePosixPath(execution["cwd"])
        selection["files"] = [(prefix / file).as_posix() for file in selection["files"]]
        selection["tests"] = [(prefix / test).as_posix() for test in selection["tests"]]
        selection["skipped_tests"] = [
            (prefix / test).as_posix() for test in selection["skipped_tests"]
        ]
    except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError) as exc:
        evidence_error = f"Filtered Make evidence could not be verified: {exc}"
        return (
            {
                "exit_code": code,
                "error": f"{process_error}\nSecondary: {evidence_error}"
                if process_error
                else evidence_error,
            },
            None,
            [],
        )
    return result, selection, observations


def filtered_report_current(log: Path) -> bool:
    """Verify the retained parent report against the digest sealed in the command log."""
    prefix = b"FACTORY_FILTERED_REPORT "
    try:
        with file_reader.open_binary(log) as stream:
            digests = [
                line.removeprefix(prefix).strip() for line in stream if line.startswith(prefix)
            ]
        report = log.with_suffix(".filtered-make") / "result.json"
        return digests == [file_sha256(report).encode()]
    except OSError, ValueError:
        return False


def factory_check_observations(report: Report) -> list[Verification]:
    observations: list[Verification] = []
    for stage in report["stages"]:
        tests = stage.get("tests")
        counts = (
            {
                "completed_test_count": tests["executed"],
                "skipped_test_count": tests["skipped"],
                "selected": tests["collected"],
            }
            if tests
            else {}
        )
        observations.append(
            {
                "suite": stage["stage"],
                "scope": "full",
                "phase": "check",
                "result": stage["status"],
                "counts": counts,
                "failures": [],
                "diagnostics": [],
            }
        )
        if tests:
            observations[-1]["complete"] = stage["status"] == "PASS"
    return observations


def read_artifact(path: Path) -> str:
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 8_000_000:
        raise ValueError("Invalid or oversized verification artifact")
    return path.read_text(encoding="utf-8", errors="replace")


def short(text: str) -> str:
    return " ".join(text.split())[:500]


def _failures(directory: Path, started: float) -> list[Failure]:
    path = directory / "junit.xml"
    if not path.is_file():
        return []
    if path.stat().st_mtime < started:
        raise ValueError("JUnit predates command")
    failures = []
    for case in ET.fromstring(read_artifact(path)).iter("testcase"):
        problem = case.find("failure")
        if problem is None:
            problem = case.find("error")
        if problem is None:
            continue
        text = problem.text or problem.get("message", "") or ""
        failure: Failure = {"name": case.get("name", "unnamed"), "diagnostic": short(text)}
        location = re.search(r"(?:file://)?([^\s()]+\.(?:dart|py|js|ts)):(\d+)(?::\d+)?", text)
        if location:
            failure["location"] = location.group(0)
        failures.append(failure)
    return failures


def _event_message(failure: Failure, text: str) -> None:
    locations = re.findall(r"(?:file://)?([^\s()]+\.dart):(\d+)(?::(\d+))?", text)
    project = next(
        (item for item in locations if "/test/" in item[0] or item[0].startswith("test/")), None
    )
    if project is not None:
        failure["location"] = ":".join(part for part in project if part)
    lines = text.splitlines()
    useful = [
        line.strip()
        for line in lines
        if line.strip()
        and not line.startswith(
            (
                "═",
                "#",
                "<",
                "When the exception",
                "This was caught",
                "The test description",
                "The following",
            )
        )
    ]
    if any(
        marker in text
        for marker in ("Expected:", "Actual:", "TestFailure", "Golden", "Exception", "Error:")
    ):
        failure["diagnostic"] = short(" ".join(useful[:7]))


def _enrich_failures(directory: Path, failures: list[Failure], started: float) -> None:
    """Stream protocol messages for failing identities only; never retain passing cases."""
    path = directory / "flutter-events.jsonl"
    if not failures or not path.is_file():
        return
    if path.is_symlink() or path.stat().st_mtime < started:
        raise ValueError("Invalid or stale Flutter event artifact")
    names = {failure["name"] for failure in failures}
    by_id: dict[int, Failure] = {}
    failed_ids: set[int] = set()
    reused_ids: set[int] = set()
    suites: dict[int, str] = {}
    with path.open(encoding="utf-8", errors="replace") as stream:
        for line in iter(lambda: stream.readline(1_000_001), ""):
            if len(line) > 1_000_000:
                continue
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if not isinstance(event, dict):
                continue
            if event.get("type") == "suite":
                suite = event.get("suite", {})
                if (
                    isinstance(suite, dict)
                    and type(suite.get("id")) is int
                    and isinstance(suite.get("path"), str)
                ):
                    suites[suite["id"]] = suite["path"]
            elif event.get("type") == "testStart":
                test = event.get("test", {})
                if (
                    not isinstance(test, dict)
                    or not isinstance(test.get("name"), str)
                    or test["name"] not in names
                    or type(test.get("id")) is not int
                ):
                    continue
                if test["id"] in by_id:
                    reused_ids.add(test["id"])
                    continue
                failure: Failure = {
                    "name": test["name"],
                    "diagnostic": "Failure observed in Flutter protocol; see retained log",
                }
                by_id[test["id"]] = failure
                url = test.get("root_url") or test.get("url")
                suite_id = test.get("rootSuiteID", test.get("suiteID"))
                file = (
                    unquote(urlparse(url).path)
                    if isinstance(url, str) and url.startswith("file:")
                    else suites.get(suite_id)
                    if type(suite_id) is int
                    else None
                )
                if file:
                    failure["path"] = file
                    number = test.get("root_line") if test.get("root_url") else test.get("line")
                    failure.setdefault(
                        "location", file + (":" + str(number) if type(number) is int else "")
                    )
            elif type(event.get("testID")) is int and event["testID"] in by_id:
                failure = by_id[event["testID"]]
                if event.get("type") == "print" and isinstance(event.get("message"), str):
                    _event_message(failure, event["message"])
                elif event.get("type") == "testDone" and event.get("result") in {
                    "failure",
                    "error",
                }:
                    failed_ids.add(event["testID"])
                elif event.get("type") == "error":
                    failed_ids.add(event["testID"])
                    if (
                        failure["diagnostic"]
                        == "Failure observed in Flutter protocol; see retained log"
                    ):
                        failure["diagnostic"] = short(str(event.get("error", "")))
                    _event_message(
                        failure,
                        str(event.get("error", "")) + "\n" + str(event.get("stackTrace", "")),
                    )

    _commit_failed_events(failures, by_id, failed_ids, reused_ids)


def _commit_failed_events(
    failures: list[Failure], by_id: dict[int, Failure], failed_ids: set[int], reused_ids: set[int]
) -> None:
    for name in {failure["name"] for failure in failures}:
        indexes = [index for index, failure in enumerate(failures) if failure["name"] == name]
        observed = [
            failure
            for test_id, failure in by_id.items()
            if failure["name"] == name and test_id in failed_ids and test_id not in reused_ids
        ]
        if len(observed) != len(indexes):
            continue
        for index, observed_failure in zip(indexes, observed, strict=True):
            if (
                len(indexes) == 1
                and observed_failure["diagnostic"]
                == "Failure observed in Flutter protocol; see retained log"
            ):
                observed_failure["diagnostic"] = failures[index]["diagnostic"]
            failures[index] = observed_failure


def _unittest_failures(lines: list[str]) -> list[Failure]:
    failures = []
    for index, line in enumerate(lines):
        match = re.match(r"(?:FAIL|ERROR): (.+)", line)
        if not match:
            continue
        block = []
        for detail in lines[index + 1 :]:
            if detail.startswith(("======", "Ran ", "FAIL:", "ERROR:")):
                break
            block.append(detail)
        text = "\n".join(block)
        diagnostic = next(
            (detail for detail in reversed(block) if re.search(r"Error:|Exception:", detail)),
            "See retained command log",
        )
        failure: Failure = {"name": match[1], "diagnostic": short(diagnostic)}
        locations = re.findall(r'File "([^"\n]+)", line (\d+)', text)
        if locations:
            failure["location"] = ":".join(locations[-1])
        failures.append(failure)
    return failures


def _report(directory: Path, started: float) -> Verification:
    data = json.loads(read_artifact(directory / "summary.json"))
    if "runs" in data:
        runs = data["runs"]
        if not isinstance(runs, list) or not runs:
            raise ValueError("Missing aggregate child reports")
        data = {
            "suite": "e2e",
            "scope": data["scope"],
            "phase": "e2e",
            "started_at": min(item["started_at"] for item in runs),
            "exit_code": 0 if data["status"] == "passed" else 1,
            **{
                key: sum(item.get(key, 0) for item in runs)
                for key in (
                    "completed_test_count",
                    "skipped_test_count",
                    "passed",
                    "failures",
                    "errors",
                )
            },
            "event_stream_complete": all(
                item.get("event_stream_complete") is True for item in runs
            ),
            "event_stream_issues": [
                issue for item in runs for issue in item.get("event_stream_issues", [])
            ],
        }
    if (
        not all(
            isinstance(data.get(key), str) and data[key].strip()
            for key in ("suite", "scope", "phase", "started_at")
        )
        or type(data.get("exit_code")) is not int
    ):
        raise ValueError("Invalid report identity or exit status")
    # Printed paths alone cannot authorize stale build artifacts from earlier attempts.
    if (
        not started
        <= datetime.fromisoformat(data["started_at"]).timestamp()
        <= datetime.now().timestamp()
    ):
        raise ValueError("Report predates command")
    counts = {
        key: data[key]
        for key in ("completed_test_count", "skipped_test_count", "passed", "failures", "errors")
        if type(data.get(key)) is int and data[key] >= 0
    }
    diagnostics = [
        short(item) for item in data.get("event_stream_issues", []) if isinstance(item, str)
    ]
    if data.get("event_stream_complete") is False:
        diagnostics.append("Incomplete test event stream")
    is_tests = data["suite"] in {"unit", "goldens", "e2e"} or str(data["suite"]).startswith("e2e:")
    if is_tests and not (
        type(data.get("completed_test_count")) is int and data["completed_test_count"] > 0
    ):
        diagnostics.append("Missing nonzero completed test count")
    if not _consistent_counts(counts):
        diagnostics.append("Inconsistent completed/pass/failure/error counts")
    failures = _failures(directory, started)
    _enrich_failures(directory, failures, started)
    if counts.get("failures", 0) + counts.get("errors", 0) > len(failures):
        diagnostics.append("Some failed test identities unavailable; inspect retained log")
    if is_tests and data.get("event_stream_complete") is not True:
        diagnostics.append("Missing complete test event stream evidence")
    if is_tests and not {"completed_test_count", "passed", "failures", "errors"} <= counts.keys():
        diagnostics.append("Missing required test counts")
    if data["exit_code"] == 0 and (
        failures or counts.get("failures", 0) or counts.get("errors", 0)
    ):
        diagnostics.append("Successful exit contradicts reported test failures/errors")
    result: Verification = {
        "suite": str(data["suite"]),
        "scope": str(data["scope"]),
        "phase": str(data["phase"]),
        "result": "BLOCKED"
        if diagnostics and data["exit_code"] == 0
        else "PASS"
        if data["exit_code"] == 0
        else "FAIL",
        "counts": counts,
        "failures": failures,
        "diagnostics": diagnostics,
    }
    if is_tests:
        result["complete"] = (
            data.get("event_stream_complete") is True
            and {"completed_test_count", "skipped_test_count", "passed", "failures", "errors"}
            <= counts.keys()
            and counts.get("completed_test_count", 0) > 0
            and counts.get("completed_test_count")
            == sum(counts.get(key, 0) for key in ("passed", "failures", "errors"))
            and all(
                issue == "Flutter JSONL final done event reported failure."
                for issue in data.get("event_stream_issues", [])
            )
        )
    log = directory / "stage.log"
    if result["result"] != "PASS" and log.is_file():
        if log.stat().st_mtime < started:
            raise ValueError("Stage log predates command")
        result["diagnostics"].extend(
            short(line)
            for line in read_artifact(log).splitlines()
            if re.search(
                r"error|warning|exception|failed|not found|info [•:]|^Changed ", line, re.IGNORECASE
            )
        )
        result["diagnostics"] = result["diagnostics"][:8]
    return result


def invalid_report(reason: str) -> Verification:
    return {
        "suite": "unknown",
        "scope": "unknown",
        "phase": "report-validation",
        "result": "BLOCKED",
        "counts": {},
        "failures": [],
        "diagnostics": [reason],
    }


def capture(
    log: Path,
    root: Path,
    started: float,
    exit_code: int | None = None,
    *,
    result_format: str | None = None,
    formatting_paths: dict[str, str] | None = None,
    stderr: Path | None = None,
) -> list[Verification]:
    """Only inspect reports explicitly emitted by this physical command, within its root."""
    results = []
    seen = set()
    try:
        lines = read_artifact(log).splitlines()
        if stderr is not None:
            lines.extend(read_artifact(stderr).splitlines())
    except OSError, ValueError:
        return [invalid_report("Command log unavailable or exceeds artifact read limit")]
    if formatting_paths is not None:
        return [_lint_observation(lines, formatting_paths, exit_code)]
    for line in lines:
        match = (
            re.match(
                r"(?:OK|FAIL|PARTIAL PASS) suite=\S+ .*? report=(.+?)(?: log=| \(does not satisfy|$)",
                line,
            )
            if result_format == "anistar-quality"
            else None
        )
        if not match or match[1] in seen:
            continue
        seen.add(match[1])
        directory = Path(match[1])
        if not directory.is_absolute():
            directory = root / directory
        if (
            not any(
                directory.resolve().is_relative_to(root.resolve() / part)
                for part in ("build/quality", "build/e2e")
            )
            or directory.is_symlink()
        ):
            continue
        try:
            results.append(_report(directory, started))
        except OSError, ValueError, KeyError, TypeError, ET.ParseError:
            results.append(invalid_report("Current structured report unavailable or invalid"))
    if not results:
        return [_unstructured_observation(lines, exit_code, result_format)]
    if any(item["suite"] == "e2e" for item in results):
        results = [item for item in results if not item["suite"].startswith("e2e:")]
    return results


def _unittest_summary(lines: list[str]) -> tuple[dict[str, int], str | None]:
    useful = [line for line in lines if line.strip()]
    summaries = [
        (index, int(match[1]))
        for index, line in enumerate(useful)
        if (match := re.fullmatch(r"Ran (\d+) tests? in \d+(?:[.]\d+)?s", line))
    ]
    if not summaries:
        return {}, None
    if len(summaries) != 1 or summaries[0][0] + 1 == len(useful):
        return {}, "incomplete"
    index, selected = summaries[0]
    match = re.fullmatch(r"(OK|FAILED)(?: \(([a-z ]+=\d+(?:, [a-z ]+=\d+)*)\))?", useful[index + 1])
    if match is None:
        return {}, "incomplete"
    reported = {
        key.strip(): int(value) for key, value in re.findall(r"([a-z ]+)=(\d+)", match[2] or "")
    }
    counts = {key: reported[key] for key in ("failures", "errors") if key in reported}
    skipped = reported.get("skipped", 0)
    completed = selected - skipped
    counts.update(
        selected=selected,
        skipped_test_count=skipped,
        completed_test_count=completed,
        passed=max(0, completed - sum(counts.values())),
    )
    return counts, match[1]


def _unstructured_observation(
    lines: list[str], exit_code: int | None, result_format: str | None
) -> Verification:
    # Remove terminal styling only for recognition. The retained logs stay byte-for-byte intact.
    lines = [re.sub(r"\x1b\[[0-9;:]*m", "", line) if "\x1b[" in line else line for line in lines]
    diagnostics = [
        short(line)
        for line in lines
        if re.search(
            r"(?:Error:|Exception:|error [•:]|FAILED |No tests ran|No tests found|command not found)",
            line,
        )
    ][:8]
    counts, status = _unittest_summary(lines)
    failures = _unittest_failures(lines)
    if status == "incomplete":
        diagnostics.append("Incomplete unittest result footer")
    if result_format:
        diagnostics.append("Expected current structured command report unavailable")
    empty = ("completed_test_count" in counts and counts["completed_test_count"] <= 0) or any(
        re.match(r"\s*(?:=+\s*|error:\s*)?no tests (?:ran|found)\b", line, re.IGNORECASE)
        for line in lines
    )
    if empty:
        diagnostics.append("Zero executed tests")
    contradictory = exit_code == 0 and bool(
        status == "FAILED" or failures or counts.get("failures", 0) or counts.get("errors", 0)
    )
    if contradictory:
        diagnostics.append("Successful exit contradicts unittest failures/errors")
    observation: Verification = {
        "suite": "unknown",
        "scope": "unknown",
        "phase": "command",
        "result": "BLOCKED"
        if exit_code is None or empty or contradictory or status == "incomplete" or result_format
        else "PASS"
        if exit_code == 0
        else "FAIL",
        "counts": counts,
        "failures": failures,
        "diagnostics": ["Structured diagnostics unavailable; inspect retained log", *diagnostics],
    }
    if status == "OK" and observation["result"] == "PASS":
        # The footer counts executions without describing how the suite was selected.
        observation.update({"suite": "unittest", "complete": True})
    return observation


def _lint_observation(
    lines: list[str], paths: dict[str, str], exit_code: int | None
) -> Verification:
    failures: dict[str, Failure] = {}
    if exit_code == 2:
        for message, location in pairwise(lines):
            if message != "unformatted: File would be reformatted":
                continue
            match = re.fullmatch(
                r"  --> ([^:\s]+\.py):([1-9][0-9]{0,6}):([1-9][0-9]{0,6})", location
            )
            if match is None or (path := paths.get(match[1])) is None:
                continue
            failures.setdefault(
                path,
                {
                    "name": "ruff-format",
                    "diagnostic": "Ruff reports that this file would be reformatted.",
                    "path": path,
                    "location": f"{path}:{match[2]}:{match[3]}",
                },
            )
            if len(failures) == 8:
                break
    return {
        "suite": "lint",
        "scope": "full",
        "phase": "check",
        "result": "BLOCKED" if exit_code is None else "PASS" if exit_code == 0 else "FAIL",
        "counts": {},
        "failures": list(failures.values()),
        "diagnostics": [],
    }
