"""Reserve a shared paired-eval budget and collect evidence from the pinned runner reports."""

import json
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from factory.runtime.retro.models import Identifier, Text
from factory.runtime.workflow_core import digest, graph_identity, relative, require


class EvalAction(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    report_file: Text
    case_id: Text
    attempt_id: Identifier
    arm: Literal["baseline", "candidate"]
    sample: Literal["problem", "control", "combined"]
    criterion: Identifier
    control_criterion: Identifier | None = None


class Reserve(EvalAction):
    action: Literal["reserve-trial"]
    token_cap: int = Field(gt=0)
    pair_budget: int = Field(gt=0)


class Result(EvalAction):
    action: Literal["trial-result"]


def _read(root: Path, request: EvalAction) -> tuple[dict[str, Any], dict[str, Any], str]:
    path = Path(request.report_file)
    report_path = path if path.is_absolute() else relative(root, request.report_file)
    raw = report_path.read_bytes()
    report = json.loads(raw)
    case = report["cases"].get(request.case_id)
    require(case, "Case absent from pinned report")
    attempts = case["attempts"]
    require(
        len(attempts) == 1 and attempts[0]["attempt_id"] == request.attempt_id,
        "Prepare one identified attempt per reservation",
    )
    require(
        sum(len(c["attempts"]) for c in report["cases"].values()) == 1,
        "Report must account for one reserved executor",
    )
    return report, attempts[0], digest(raw)


def budget_status(bank: dict[str, Any]) -> dict[str, Any]:
    spent = sum(
        slot["observed_tokens"]
        for slot in bank["slots"].values()
        if slot.get("observed_tokens") is not None
    )
    hold = sum(
        max(slot["cap"], slot.get("observed_tokens") or 0)
        for slot in bank["slots"].values()
        if not slot.get("complete_measurement")
    )
    known = sum(
        slot["observed_tokens"]
        for slot in bank["slots"].values()
        if slot.get("complete_measurement")
    )
    return {
        "limit": bank["limit"],
        "observed_tokens": spent
        if any(s.get("observed_tokens") is not None for s in bank["slots"].values())
        else None,
        "attempts": sum(
            s.get("issued_attempts", 1 + len(s.get("companions", [])))
            for s in bank["slots"].values()
        ),
        "maximum_attempts": 4,
        "reserved_or_unmeasured": hold,
        "remaining": max(0, bank["limit"] - known - hold),
        "open": [k for k, v in bank["slots"].items() if "status" not in v],
    }


def _scoped_paths(root: Path, report: dict[str, Any], files: list[str]) -> dict[str, str]:
    base = Path(report["factory_source"])
    paths = {}
    for filename in files:
        candidate = relative(root, filename)
        paths[filename] = (
            candidate.relative_to(base).as_posix() if candidate.is_relative_to(base) else filename
        )
    return paths


def _edition(tree: dict[str, Any], files: dict[str, str]) -> dict[str, dict[str, str]]:
    result = {}
    for filename, name in files.items():
        entry = tree.get(name)
        if entry is None:
            result[filename] = {"sha256": "DELETED", "mode": "absent"}
            continue
        require(entry[0] == "file", "Paired checks need regular factory files")
        result[filename] = {"sha256": entry[1], "mode": "100755" if entry[2] else "100644"}
    return result


def _tree_pin(tree: dict[str, Any]) -> str:
    return digest(json.dumps(tree, sort_keys=True, separators=(",", ":")).encode())


def _factory_record(root: Path, report: dict[str, Any], child: dict[str, Any]) -> dict[str, Any]:
    tree = report.get("factory_records")
    require(
        isinstance(tree, dict) and _tree_pin(tree) == report["factory_hash"],
        "Need the runner's inventory matching its pinned factory snapshot",
    )
    assert isinstance(tree, dict)
    paths = _scoped_paths(root, report, child["approved_files"])
    scoped = set(paths.values())
    parents = {str(parent) for name in scoped for parent in Path(name).parents}
    background = {
        name: item
        for name, item in tree.items()
        if name not in scoped and not (name in parents and item == ["directory"])
    }
    return {
        "edition": _edition(tree, paths),
        "installed_paths": paths,
        "background": _tree_pin(background),
    }


def _check_pair_format(bank: dict[str, Any]) -> None:
    require(
        not bank["slots"] or bank.get("schema") == 2,
        "Existing comparison precedes version evidence; retain its recorded budget and history",
    )


def _comparable_options(options: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in options.items() if key != "factory"}


def _measured_outcome(attempt: dict[str, Any], args: EvalAction) -> str:
    grades = attempt.get("criteria") or {}
    if attempt["status"] not in {"PASS", "FAIL"}:
        return str(attempt["status"])
    outcome = grades.get(args.criterion, {}).get("status")
    if args.control_criterion and grades.get(args.control_criterion, {}).get("status") != "PASS":
        return "INCONCLUSIVE"
    if any(
        value.get("status") not in {"PASS", "NOT_APPLICABLE"}
        for name, value in grades.items()
        if name != args.criterion
    ):
        return "INCONCLUSIVE"
    return str(outcome) if outcome in {"PASS", "FAIL"} else "INCONCLUSIVE"


def reserve(root: Path, child: dict[str, Any], args: Reserve) -> dict[str, Any]:
    report, attempt, _ = _read(root, args)
    bank = child.setdefault("trials", {"limit": args.pair_budget, "slots": {}, "schema": 2})
    _check_pair_format(bank)
    bank["schema"] = 2
    require(bank["limit"] == args.pair_budget, "Pair budget already pinned")
    basis = {
        k: report[k] for k in ("dataset_sha256", "fixtures_sha256", "evaluator_sha256", "profile")
    }
    basis["environment"] = report["environment"]
    same = bank.setdefault("basis", basis)
    require(basis == same, "Fixture, evaluator, dataset or execution profile changed")
    require(
        report["options"]["budget_tokens"] == args.token_cap,
        "Pin this attempt's executor and judgment budget in the runner",
    )
    companions = report["cases"][args.case_id]["companion_trials"]
    require(
        isinstance(companions, list)
        and all(isinstance(name, str) for name in companions)
        and len(companions) == len(set(companions)),
        "Missing or invalid companion session declaration",
    )
    require(
        (args.control_criterion is not None) == (args.sample == "combined")
        and args.control_criterion != args.criterion,
        "Name distinct problem and control criteria for a combined trial",
    )
    factory = _factory_record(root, report, child)
    if args.arm == "baseline":
        require(
            factory["edition"] == child["before"],
            "Baseline snapshot does not match the saved preimages",
        )
    slot = {
        "companions": companions,
        **factory,
        "criterion": args.criterion,
        "control_criterion": args.control_criterion,
        "arm": args.arm,
        "sample": args.sample,
        "case": args.case_id,
        "run": report["run_id"],
        "factory": report["factory_hash"],
        "cap": args.token_cap,
        "report_file": args.report_file,
        "options": dict(report["options"]),
    }
    prior = bank["slots"].get(args.attempt_id)
    if prior:
        require(
            all(prior[k] == v for k, v in slot.items()),
            "Attempt already belongs to a different comparison",
        )
    else:
        require(attempt["status"] == "QUEUED", "Reserve before starting the executor")
        budget = budget_status(bank)
        require(not budget["open"], "Settle the previously reserved attempt first")
        minimum = 2 * args.token_cap if not bank["slots"] else args.token_cap
        sessions = 1 + len(companions)
        required_sessions = sessions * (2 if not bank["slots"] else 1)
        if budget["attempts"] + required_sessions > 4 or budget["remaining"] < minimum:
            stop = {
                "action": "budget-exhausted",
                "budget": budget,
                "needed": minimum,
                "sample": args.sample,
                "arm": args.arm,
            }
            bank["stop"] = stop
            return stop
        for existing in bank["slots"].values():
            require(
                existing["background"] == slot["background"],
                "Factory files outside the checked scope changed",
            )
            if existing["sample"] == args.sample:
                require(
                    existing["case"] == args.case_id
                    and existing["criterion"] == args.criterion
                    and existing["control_criterion"] == args.control_criterion
                    and _comparable_options(existing["options"])
                    == _comparable_options(slot["options"]),
                    "Use the same case, criteria and limits on both versions",
                )
            if existing["arm"] == args.arm:
                require(
                    existing["factory"] == slot["factory"],
                    "Factory changed within this arm; reconcile the checked version",
                )
            else:
                require(
                    existing["factory"] != slot["factory"],
                    "Baseline and candidate need distinct tested factory snapshots",
                )
        if args.arm == "candidate":
            require(
                any(
                    s["arm"] == "baseline"
                    and s["sample"] == args.sample
                    and s.get("measured_outcome")
                    == ("PASS" if args.sample == "control" else "FAIL")
                    for s in bank["slots"].values()
                ),
                "Need the matching executed baseline before the candidate",
            )
        bank["slots"][args.attempt_id] = slot
    return {"attempt": args.attempt_id, "run": report["run_id"], "budget": budget_status(bank)}


def result(root: Path, child: dict[str, Any], args: Result) -> dict[str, Any]:
    report, attempt, checksum = _read(root, args)
    bank = child["trials"]
    _check_pair_format(bank)
    slot = bank["slots"].get(args.attempt_id)
    require(
        slot
        and slot["run"] == report["run_id"]
        and slot["case"] == args.case_id
        and slot["arm"] == args.arm
        and slot["sample"] == args.sample
        and slot["report_file"] == args.report_file
        and slot["criterion"] == args.criterion
        and slot["control_criterion"] == args.control_criterion
        and all(slot[k] == v for k, v in _factory_record(root, report, child).items())
        and slot["factory"] == report["factory_hash"]
        and slot["options"] == report["options"],
        "Report not bound to this reserved attempt",
    )
    require(
        {k: report[k] for k in bank["basis"]} == bank["basis"], "Approved evaluator inputs changed"
    )
    require(
        attempt["status"] in {"PASS", "FAIL", "ERROR", "NOT_APPLICABLE"},
        "Await terminal attempt result",
    )
    actual = attempt.get("actual") or {}
    target = report["profile"]["executor"]
    arms = attempt.get("companion_arms") or {}
    require(
        report["cases"][args.case_id]["companion_trials"] == slot["companions"]
        and set(arms).issubset(slot["companions"]),
        "Companion sessions differ from the reservation",
    )
    if attempt["status"] in {"PASS", "FAIL"}:
        require(
            attempt.get("factory_hash") == slot["factory"],
            "Attempt used a different factory snapshot",
        )
        require(
            all(
                isinstance(sample.get("installed_factory_records"), dict)
                and _edition(sample["installed_factory_records"], slot["installed_paths"])
                == slot["edition"]
                for sample in (attempt, *arms.values())
            ),
            "Executor workspace does not contain the selected factory edition",
        )
        require(
            set(arms) == set(slot["companions"])
            and all(
                a.get("session_id")
                and all((a.get("actual") or {}).get(k) == target[k] for k in ("model", "effort"))
                for a in arms.values()
            ),
            "Need actual executor attestation for all reserved companions",
        )
        require(
            attempt.get("session_id")
            and all(actual.get(k) == target[k] for k in ("model", "effort")),
            "Need actual executor model/effort attestation",
        )
    if attempt["status"] == "NOT_APPLICABLE":
        require(
            attempt.get("reason")
            and not any(attempt.get(k) for k in ("session_id", "reserved_at", "usage"))
            and not arms
            and not attempt.get("judge_calls"),
            "Not-applicable needs the runner's pre-executor reason",
        )
        return _settle(
            bank,
            slot,
            args.attempt_id,
            {
                "status": "NOT_APPLICABLE",
                "measured_outcome": "NOT_APPLICABLE",
                "reason": attempt["reason"],
                "issued_attempts": 0,
                "observed_tokens": 0,
                "complete_measurement": True,
                "report_sha256": checksum,
            },
        )
    # The standard runner aggregates executor, nested worker and Judge calls.
    observed = report["summary"].get("observed_tokens")
    calls = [attempt, *(attempt.get("judge_calls") or ())]
    calls.extend(arms.values())
    workers = [(a.get("native_workers") or {}) for a in (attempt, *arms.values())]
    for index in workers:
        calls.extend(index.get("runtime", {}).values())
    for edition in attempt.get("assessment_history") or []:
        calls.extend(edition.get("judge_calls") or ())

    measured = sum(
        isinstance(c.get("usage"), dict)
        and all(
            type(c["usage"].get(k)) is int and c["usage"][k] >= 0
            for k in ("input_tokens", "output_tokens")
        )
        for c in calls
    )
    total = len(calls) + sum(len(i.get("missing", [])) for i in workers)
    complete = measured == total and all(i.get("native_complete") is True for i in workers)
    require(observed is None or (type(observed) is int and observed >= 0), "Invalid token usage")
    record = {
        "status": attempt["status"],
        "measured_outcome": _measured_outcome(attempt, args),
        "session_id": attempt.get("session_id"),
        "actual": actual,
        "observed_tokens": observed
        if any(
            isinstance(c.get("usage"), dict)
            and any(
                type(c["usage"].get(k)) is int and c["usage"][k] >= 0
                for k in ("input_tokens", "output_tokens")
            )
            for c in calls
        )
        else None,
        "complete_measurement": complete and isinstance(observed, int),
        "report_sha256": checksum,
        "coverage_measured": measured,
        "coverage_total": total,
    }
    return _settle(bank, slot, args.attempt_id, record)


def _settle(
    bank: dict[str, Any], slot: dict[str, Any], attempt_id: str, record: dict[str, Any]
) -> dict[str, Any]:
    if "status" in slot:
        require(
            all(slot.get(k) == v for k, v in record.items()),
            "Attempt already settled on different evidence",
        )
    slot.update(record)
    return {
        "attempt": attempt_id,
        "receipt": graph_identity(record),
        "budget": budget_status(bank),
    }


def matched(child: dict[str, Any], after: dict[str, dict[str, str]]) -> bool:
    slots = list(child.get("trials", {}).get("slots", {}).values())

    def has(arm: str, sample: str, status: str) -> bool:
        return any(
            s["arm"] == arm
            and s["sample"] == sample
            and s.get("measured_outcome") == status
            and s["edition"] == (child["before"] if arm == "baseline" else after)
            for s in slots
        )

    return (has("baseline", "combined", "FAIL") and has("candidate", "combined", "PASS")) or (
        has("baseline", "problem", "FAIL")
        and has("candidate", "problem", "PASS")
        and has("baseline", "control", "PASS")
        and has("candidate", "control", "PASS")
    )
