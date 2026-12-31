"""Orchestrator control commands, archive gates and atomic dispatch of its final Teacher job."""

from __future__ import annotations

import time
from contextlib import ExitStack
from pathlib import Path
from typing import TYPE_CHECKING

from factory.diagnostics.events import event
from factory.isolated_runs.binding import Binding, control_directory, read_binding
from factory.maintenance import reservation
from factory.processes import engine
from factory.runtime import final_review, teacher
from factory.runtime.contracts import State
from factory.runtime.knowledge.teacher_models import TeacherJob
from factory.runtime.observability import acpx_usage as telemetry
from factory.runtime.transport import evidence as transport_evidence
from factory.runtime.workflow_core import Invalid, require
from factory.runtime.workspace import accepted_commit

if TYPE_CHECKING:
    from factory.runtime.workflow import Ledger


def set_paused(ledger: Ledger, reason: str | None) -> None:
    with ledger.locked():
        state = ledger.read()
        require(state["status"] == "active", "Run is not active")
        require(not state.get("isolated_question"), "Answer the open owner question first")
        if reason is None:
            require(state.get("pause_reason"), "Run is not paused")
            del state["pause_reason"]
            ledger.save(state, "resumed")
        else:
            require(reason.strip(), "User pause/stop reason required")
            state["pause_reason"] = reason
            ledger.save(state, "paused", reason=reason)


def _complete(
    ledger: Ledger, state: State, accepted_sha: str | None, managed: tuple[Path, Binding] | None
) -> TeacherJob:
    if managed is None:
        ledger.check_completion(state)
    else:
        accepted_sha = ledger.finalize_managed_terminal(state, state["summary"], *managed)
    # The coordinator has consumed the terminal evidence for this successful run.
    processed = state.setdefault("processed_results", [])
    acknowledged = set(processed)
    for dispatch_id, ref in state.get("report_index", {}).items():
        if dispatch_id not in acknowledged:
            processed.append(dispatch_id)
            state["events"].append(
                {
                    "event": "result_acknowledged",
                    "at": time.time(),
                    "node": ref["node_id"],
                    "dispatch_id": dispatch_id,
                }
            )
    state["status"] = "completed"
    if accepted_sha is not None:
        require(
            managed is not None or accepted_commit(ledger.root) == accepted_sha,
            "Accepted commit changed during archive",
        )
        state["isolated_accepted_sha"] = accepted_sha
    review = teacher.run_review_event(state)
    if accepted_sha is not None:
        control = control_directory()
        require(control is not None, "Isolated Teacher event requires the run binding")
        assert control is not None
        source_branch = read_binding(control).source_branch
        review.checkout = f"refs/heads/{source_branch}" if source_branch is not None else None
    state["final_teacher_event"] = review.key()
    return review


def _cancel(
    ledger: Ledger, state: State, failure: str | None, failure_authority: str | None
) -> None:
    from factory.runtime.scheduling.orchestrator_graph import Checkpoint, Hold
    from factory.runtime.workflow_config import check_config

    try:
        check_config(state)
    except Invalid as exc:
        state["route_holds"] = {"run": str(exc)}
    else:
        nodes = {node["id"]: node for node in state["graph"]["nodes"]}
        outcomes = Checkpoint(state, nodes, ledger).evaluate(list(nodes))
        state["route_holds"] = {
            key: outcome.reason
            for key, outcome in outcomes.items()
            if isinstance(outcome, Hold) and outcome.required == "resolve_graph"
        }
    state["status"] = "cancelled"
    if failure is not None:
        assert failure_authority is not None
        state["isolated_failure"] = failure
        state["isolated_failure_authority"] = failure_authority


def _cleanup_cancelled(state: State) -> None:
    if state["status"] == "cancelled":
        from factory.runtime.implement_runtime import cleanup_cancelled_answer_proofs

        cleanup_cancelled_answer_proofs(state)


def archive(
    ledger: Ledger,
    outcome: str,
    summary: str,
    probe: telemetry.SessionProbe | None,
    *,
    accepted_sha: str | None = None,
    failure: str | None = None,
    failure_authority: str | None = None,
    managed: tuple[Path, Binding] | None = None,
) -> str:
    if outcome not in ("completed", "cancelled"):
        raise Invalid("Only terminal runs can be archived")
    with reservation(ledger.root), ledger.locked(), ExitStack() as locks:
        state = ledger.read()
        require(summary, "Final summary required")
        require(not ledger.active_commands(state), "Unresolved project commands")
        if failure is not None:
            require(
                failure_authority is not None
                and failure_authority in state.get("isolated_failure_authorizations", []),
                "Final failure requires a recorded owner answer authorizing closure",
            )
        if state["status"] != "active":
            require(
                state["status"] == outcome and state["summary"] == summary,
                "Terminal history is immutable",
            )
            if managed is not None:
                ledger.verify_archived_terminal(state, *managed)
            _cleanup_cancelled(state)
            ledger.runs.cleanup_paths(ledger.root, state)
            return ledger.runs.reference(
                ledger.root, state["run_id"], stored_source=state["archive_path"]
            ).location

        require(
            all(
                v["status"] not in {"reserved", "running", "unknown"}
                for v in state["nodes"].values()
            ),
            "Outstanding runtime work",
        )
        owners = final_review.owned_reviews(state)
        if outcome == "completed":
            links = {
                binding["review_id"]
                for binding in state.get("review_bindings", {}).values()
                if "review_id" in binding
            }
            for child in sorted(owners.keys() | links):
                locks.enter_context(engine.process_lock(ledger.root, child))
        if owners:
            state["events"].extend(
                final_review.terminal_reviews(
                    ledger.root,
                    state,
                    owners,
                    cancelling=summary if outcome == "cancelled" else None,
                )
            )
        state["summary"] = summary
        reference = ledger.runs.reference(ledger.root, state["run_id"])
        state["archive_path"] = reference.source
        review = None
        if outcome == "completed":
            review = _complete(ledger, state, accepted_sha, managed)
        else:
            _cancel(ledger, state, failure, failure_authority)

        pending = transport_evidence.pending_transports(ledger.root, state)
        usage = telemetry.collect(state, probe=probe)
        state["events"].append({"event": "archived", "at": time.time()})
        ledger.runs.commit_archive(ledger.root, state, usage, pending, review)
        _cleanup_cancelled(state)
        event("archived", run_id=state["run_id"], outcome=state["status"])
        return reference.location
