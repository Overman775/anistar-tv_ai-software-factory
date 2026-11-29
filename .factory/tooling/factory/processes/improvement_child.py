"""Handoff one finding to ordinary Implement and reconcile its sealed result."""

import json
import time
from pathlib import Path, PurePosixPath
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from factory.database.provider import current_database
from factory.processes import improvement_patch, improvement_trials
from factory.processes.records import ProcessRun
from factory.runtime.contracts import Config, Graph, State
from factory.runtime.knowledge.retune import ProbeResult, compare
from factory.runtime.retro.models import AttemptUpdate, FileVersion, Identifier, RepoPath, Text
from factory.runtime.scheduling.escalation_policy import limits
from factory.runtime.workflow import Ledger
from factory.runtime.workflow_config import load_config, verify_instruction_pin
from factory.runtime.workflow_core import digest, graph_identity, relative, require, snapshot
from factory.runtime.workflow_graph import expand_intake_checks


class Request(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Prepare(Request):
    action: Literal["prepare"]
    files: list[RepoPath] = Field(min_length=1)
    case_check: Identifier
    control_check: Identifier
    verification: Literal["command", "behavior"]


class Start(Request):
    action: Literal["start"]
    proposal: Identifier


class Prediction(Request):
    action: Literal["predict"]
    dispatch: Identifier
    handle: Text
    expectation: Text


class Stop(Request):
    action: Literal["stop"]
    reason: Text
    baseline: Identifier | None = None


class Collect(Request):
    action: Literal["collect"]
    baseline: Identifier
    candidate: Identifier
    original_control: Identifier
    candidate_control: Identifier


def _paths(run: ProcessRun) -> tuple[Path, Path, str]:
    repo = Path(run.subject["intake"]["repository"])
    name = f".factory/memory/self-improvement/{run.run_id}"
    return repo, relative(repo, name) / "blobs", name + "/task.md"


def _prepare(root: Path, run: ProcessRun, args: Prepare) -> dict[str, Any]:
    selected = run.state.facts["selection"]["selected"]
    require(selected["route"] == "selected", "Implement needs a selected factory finding")
    repo, storage, task = _paths(run)
    allowed = [PurePosixPath(p) for p in run.subject["intake"]["allowed_paths"]]
    require(
        all(any(PurePosixPath(p).is_relative_to(a) for a in allowed) for p in args.files),
        "File outside the authorized write scope",
    )
    require(
        not any(p.startswith((".factory/memory/", ".git/")) for p in args.files),
        "Keep the controller journal and Git metadata outside the candidate",
    )
    require(
        len(args.files) == len(set(args.files)) and args.case_check != args.control_check,
        "Select distinct files and case/control checks",
    )
    registry = current_database().retro
    finding = selected["finding_id"]
    history = registry.show(root, run.subject["variant"], finding)
    require(history is not None, "Selected finding is missing")
    assert history is not None
    attempt = registry.reserve_attempt(root, run.subject["variant"], finding, run.run_id)
    require(attempt.run_id == run.run_id, f"Resume the existing attempt in {attempt.run_id}")
    before = improvement_patch.capture(repo, args.files, storage)
    source = {
        "parent": run.run_id,
        "finding": finding,
        "attempt": attempt.attempt_id,
        "problem": selected["problem"],
        "success": selected["success"],
        "control": selected["control"],
        "previous_attempts": [
            {"id": a.attempt_id, "status": a.status}
            for a in history.attempts
            if a.attempt_id != attempt.attempt_id
        ],
        "evidence": run.state.facts["preselection"]["choices"][finding]["evidence"],
        "approved_files": args.files,
        "before": before,
        "case_check": args.case_check,
        "control_check": args.control_check,
        "verification": args.verification,
    }
    instructions = (
        "# Factory finding\n\nUse ordinary single_task in the selected shared checkout. "
        "Tester records the baseline and allowed control before the candidate. "
        "Record the implementer's predicted effect before testing their candidate. "
        "Repeat the same checks with the same inputs. The final Judge reviews the checked file hashes. "
        "Leave delivery to the parent.\n\n"
        + json.dumps(source, ensure_ascii=False, sort_keys=True, indent=2)
        + "\n"
    ).encode()
    file = relative(repo, task)
    if file.exists():
        require(file.read_bytes() == instructions, "Previously persisted child source differs")
    else:
        with file.open("xb") as output:
            output.write(instructions)
    child = {"task": task, "source_sha256": digest(instructions), **source}
    run.state.facts["child"] = child
    return {"action": "prepare-workflow-proposal", "child": child}


def _matches(state: State, child: dict[str, Any]) -> bool:
    sources = list(state["graph"]["sources"].values())
    return (
        len(sources) == 1
        and sources[0].get("path") == child["task"]
        and sources[0]["kind"] == "local_task"
        and sources[0]["execution_mode"] == "single_task"
        and sources[0]["content_hash"] == child["source_sha256"]
    )


def cancel_reservation(root: Path, run: ProcessRun, reason: str) -> None:
    db = current_database()
    child = run.state.facts.get("child")
    if child:
        repo = Path(run.subject["intake"]["repository"])
        if db.runs.has_current(repo):
            state = db.runs.get_current(repo)
            require(
                state["status"] != "active" or not _matches(state, child),
                f"Stop the active Implement {state['run_id']} before cancelling its parent",
            )
    # Preparation can reserve the finding before its response is saved in the parent.
    finding = run.state.facts["selection"]["selected"]["finding_id"]
    variant = run.subject["variant"]
    history = db.retro.show(root, variant, finding)
    require(history is not None, "Selected finding is missing")
    assert history is not None
    for attempt in history.attempts:
        if attempt.run_id == run.run_id and attempt.status == "active":
            db.retro.update_attempt(
                root,
                variant,
                finding,
                attempt.attempt_id,
                AttemptUpdate(
                    request_id=graph_identity(["cancel", run.run_id]),
                    status="failed",
                    evidence=reason,
                ),
            )


def _graph(proposal: object, config: Config, child: dict[str, Any]) -> Graph:
    graph = expand_intake_checks(proposal, config)
    require(
        len(graph["tasks"]) == 1 and len(graph["sources"]) == 1,
        "Pass exactly one ordinary task to Implement",
    )
    source = next(iter(graph["sources"].values()))
    task = next(iter(graph["tasks"].values()))
    require(
        source.get("path") == child["task"]
        and source.get("kind", "local_task") == "local_task"
        and source.get("execution_mode", "single_task") == "single_task",
        "Proposal does not use the pinned local task",
    )
    require(
        task["independent_review"] and set(task["scope"]) == set(child["approved_files"]),
        "Require independent review and the pinned task scope",
    )
    require(
        {child["case_check"], child["control_check"]} <= {c["id"] for c in task["required_checks"]},
        "Register the pinned case and control checks",
    )
    for node in graph["nodes"]:
        require(
            set(node.get("owns", [])) <= set(task["scope"]), "Proposal ownership outside the source"
        )
    return graph


def _start(run: ProcessRun, args: Start, child: dict[str, Any]) -> dict[str, Any]:
    repo, _, _ = _paths(run)
    config = load_config(Path(run.subject["intake"]["config"]))
    verify_instruction_pin(config, run.subject["config_pin"])
    require(
        config["execution"]["workspace"] == "shared",
        "This handoff requires the selected shared checkout",
    )
    ledger = Ledger(repo)
    graph = _graph(ledger.runs.read_input(repo, "plan", args.proposal), config, child)
    require(
        digest(relative(repo, child["task"]).read_bytes()) == child["source_sha256"],
        "Pinned local task changed",
    )
    if ledger.runs.has_current(repo):
        state = ledger.read()
        require(_matches(state, child), "Another Implement owns this checkout; resume it first")
    else:
        # Recover a lost init response even when the ordinary workflow was already cleaned.
        events = ledger.history.census(repo, config["_project"]["data"]["id"]).events
        found = []
        for rid in dict.fromkeys(e.run_id for e in events if e.kind == "archived"):
            archived = ledger.history.archived_state(repo, rid)
            if _matches(archived, child):
                found.append(archived)
        require(len(found) <= 1, "Conflicting children point to this source")
        if found:
            state = found[0]
        else:
            require("run_id" not in child, "The recorded child is unavailable; recover its archive")
            require(
                snapshot(repo, child["approved_files"])
                == {p: v["sha256"] for p, v in child["before"].items()},
                "Candidate changed before child intake",
            )
            state = ledger.init(graph, config, config_pin=run.subject["config_pin"])
    require(_matches(state, child), "Child source identity mismatch")
    require(child.get("run_id", state["run_id"]) == state["run_id"], "Wrong recovered Implement")
    child.update(
        run_id=state["run_id"],
        proposal=args.proposal,
        retry_limits={key: limits(state, key) for key in state["graph"]["tasks"]},
    )
    return {
        "action": "follow-implement",
        "run_id": state["run_id"],
        "workspace": str(repo),
        "task": child["task"],
        "source_hash": next(iter(state["graph"]["sources"].values()))["hash"],
    }


def _observed(
    state: State, key: str, check: str, stamps: dict[str, dict[str, str]]
) -> tuple[ProbeResult, str, float]:
    receipt = state["executions"].get(key)
    require(
        receipt is not None and receipt["spec"]["id"] == check,
        "Required case/control receipt missing",
    )
    assert receipt is not None
    node = next(n for n in state["graph"]["nodes"] if n["id"] == receipt["node_id"])
    agent = node["agent"]
    require(
        agent and state["graph"]["agents"][agent]["role"] == "tester",
        "Effect evidence belongs to the assigned Tester",
    )
    expected = {p: v["sha256"] for p, v in stamps.items()}
    for path, value in expected.items():
        require(
            receipt["files"].get(path) == value
            and receipt.get("after_files", {}).get(path) == value,
            "Receipt belongs to a different candidate or changed during execution",
        )
    returned = receipt.get("result")
    require(
        returned and returned["result"] == receipt["status"] and receipt.get("ended_at"),
        "Need a terminal observed command receipt",
    )
    assert returned is not None
    fixed_inputs = {p: v for p, v in receipt["files"].items() if p not in expected}
    return (
        returned["result"],
        graph_identity([receipt["spec"], fixed_inputs, receipt["environment"]]),
        receipt["started_at"],
    )


def _predict(run: ProcessRun, child: dict[str, Any], args: Prediction) -> dict[str, Any]:
    repo, _, _ = _paths(run)
    state = Ledger(repo).read()
    require(state["run_id"] == child.get("run_id") and _matches(state, child), "Wrong child")
    require(
        any(
            n["status"] == "running"
            and n.get("role") == "implementer"
            and n.get("dispatch_id") == args.dispatch
            and n.get("handle") == args.handle
            for n in state["nodes"].values()
        ),
        "Prediction belongs to the bound Implementer",
    )
    record: dict[str, Any] = {
        "dispatch": args.dispatch,
        "handle": args.handle,
        "expectation": args.expectation,
        "files": snapshot(repo, child["approved_files"]),
    }
    predictions = child.setdefault("predictions", [])
    if predictions and all(predictions[-1].get(k) == v for k, v in record.items()):
        return dict(predictions[-1])
    record["at"] = time.time()
    predictions.append(record)
    return record


def _stop(root: Path, run: ProcessRun, child: dict[str, Any], args: Stop) -> dict[str, Any]:
    repo, _, _ = _paths(run)
    db = current_database()
    rid = child.get("run_id")
    require(isinstance(rid, str), "A child run ID is required")
    assert isinstance(rid, str)
    try:
        state = db.history.archived_state(repo, rid)
        db.history.verify_history(repo, rid, bind=False)
    except FileNotFoundError:
        state = Ledger(repo).read()
    require(state["run_id"] == rid and _matches(state, child), "Wrong child")
    outcome = "cancelled" if state["status"] == "cancelled" else "blocked"
    if args.baseline:
        status, _, _ = _observed(state, args.baseline, child["case_check"], child["before"])
        require(
            status == "PASS" and state["status"] in {"cancelled", "completed"},
            "Closing an unreproduced finding requires a passing baseline and a closed child",
        )
        outcome = "not-reproduced"
    elif outcome == "blocked":
        require(
            state.get("pause_reason")
            or any(n["status"] in {"blocked", "unknown"} for n in state["nodes"].values()),
            "Record the observed child stop before reporting a blocker",
        )
    result = {"outcome": outcome, "child": rid, "reason": args.reason, "baseline": args.baseline}
    run.state.facts["effect"] = result
    if outcome == "blocked":
        run.state.paused = args.reason
    else:
        db.retro.update_attempt(
            root,
            run.subject["variant"],
            child["finding"],
            child["attempt"],
            AttemptUpdate(
                request_id=graph_identity(result), status="failed", evidence=f"{rid}/status"
            ),
        )
        run.state.phase, run.state.terminal = "finished", "completed"
    return result


def _collect(root: Path, run: ProcessRun, child: dict[str, Any], args: Collect) -> dict[str, Any]:
    repo, storage, _ = _paths(run)
    db = current_database()
    rid = child.get("run_id")
    require(rid, "Start the ordinary child before collecting its result")
    assert isinstance(rid, str)
    state = db.history.archived_state(repo, rid)
    require(_matches(state, child), "Archived source differs from its parent")
    checked = db.history.verify_history(repo, rid, bind=False)
    before = child["before"]
    after = improvement_patch.capture(repo, child["approved_files"], storage)
    first, basis, before_at = _observed(state, args.baseline, child["case_check"], before)
    last, final_basis, after_at = _observed(state, args.candidate, child["case_check"], after)
    control, control_basis, control_at = _observed(
        state, args.original_control, child["control_check"], before
    )
    final_control, last_control, final_at = _observed(
        state, args.candidate_control, child["control_check"], after
    )
    require(
        basis == final_basis
        and control_basis == last_control
        and max(before_at, control_at) < min(after_at, final_at),
        "Compare identical checks and inputs before and after",
    )
    expected = {p: v["sha256"] for p, v in after.items()}
    require(
        any(
            p["files"] == expected
            and max(before_at, control_at) < p["at"] < min(after_at, final_at)
            for p in child.get("predictions", [])
        ),
        "Need a bound Implementer prediction for the tested candidate after baseline and before repeat",
    )
    outcome = compare(first, last, control, final_control)
    reviewers = [
        n["report"]
        for n in state["nodes"].values()
        if n.get("role") == "judge" and n.get("report") and n["status"] == "done"
    ]
    accepted = [
        r
        for r in reviewers
        if r.get("verdict") == "APPROVE"
        and r["outcome"] == "PASS"
        and all(r["files"].get(p) == v for p, v in expected.items())
    ]
    if outcome == "verified":
        require(state["status"] == "completed", "A verified change requires a completed child")
        require(accepted, "Final independent Judge approval is not bound to this candidate")
    judge = accepted[-1]["dispatch_id"] if accepted else None
    result: dict[str, Any] = {
        "outcome": outcome,
        "child": rid,
        "receipts": args.model_dump(exclude={"action"}),
        "verified_archive_files": checked,
        "judge_dispatch": judge,
        "after": after,
        "teacher_event": state.get("final_teacher_event"),
    }
    files = {
        p: FileVersion(before=v["sha256"], after=after[p]["sha256"])
        for p, v in before.items()
        if v["sha256"] != after[p]["sha256"]
    }
    if outcome == "verified":
        if child["verification"] == "behavior":
            require(
                improvement_trials.matched(child, after),
                "Need the matching baseline, candidate and control behavior trial reports",
            )
        require(files, "Effect requires a changed candidate")
        patch = improvement_patch.diff(
            repo,
            run.subject["repository_pin"]["base"] or run.subject["repository_pin"]["head"],
            before,
            after,
            storage,
        )
        path = storage.parent / "checked.patch"
        path.write_bytes(patch)
        result.update(patch=str(path.relative_to(repo)), sha256=digest(patch))
    db.retro.update_attempt(
        root,
        run.subject["variant"],
        child["finding"],
        child["attempt"],
        AttemptUpdate(
            request_id=graph_identity(result),
            status="verified" if outcome == "verified" else "failed",
            files=files if outcome == "verified" else {},
            evidence=f"{rid}/archive/{judge}" if judge else f"{rid}/checks/{args.candidate}",
        ),
    )
    run.state.facts["effect"] = result
    run.state.phase = "delivery" if outcome == "verified" else "finished"
    if outcome != "verified":
        run.state.terminal = "completed"
    return result


def advance(root: Path, run: ProcessRun, payload: dict[str, Any]) -> dict[str, Any]:
    child = run.state.facts.get("child")
    if payload.get("action") == "prepare":
        require(child is None, "Child handoff already prepared")
        return _prepare(root, run, Prepare.model_validate(payload))
    require(child is not None, "Prepare the child's pinned source and working preimages first")
    assert child is not None
    if payload.get("action") == "start":
        return _start(run, Start.model_validate(payload), child)
    if payload.get("action") in {"reserve-trial", "trial-result"}:
        require(
            child.get("run_id") and child["verification"] == "behavior",
            "Only an active behavioral comparison accepts eval attempts",
        )
        repo, _, _ = _paths(run)
        if payload["action"] == "reserve-trial":
            return improvement_trials.reserve(
                repo, child, improvement_trials.Reserve.model_validate(payload)
            )
        return improvement_trials.result(
            repo, child, improvement_trials.Result.model_validate(payload)
        )
    if payload.get("action") == "predict":
        return _predict(run, child, Prediction.model_validate(payload))
    if payload.get("action") == "stop":
        return _stop(root, run, child, Stop.model_validate(payload))
    return _collect(root, run, child, Collect.model_validate(payload))
