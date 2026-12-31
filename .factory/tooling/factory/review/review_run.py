"""Coordinate one current Review protocol on the pinned process graph."""

from __future__ import annotations

import argparse
import os
import re
import subprocess
from contextlib import chdir, nullcontext
from copy import deepcopy
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any
from uuid import uuid4

from factory.cli_output import emit_json
from factory.database.port import process_work
from factory.database.provider import current_database
from factory.database.sqlite.adapter import storage_file
from factory.gates.catalog import core_result
from factory.gates.gate_contract import digest, evidence
from factory.isolated_runs.binding import (
    binding_config,
    control_directory,
    mutation,
    read_binding,
    request_worker,
    review_transport_node,
)
from factory.maintenance import reservation, runtime_use
from factory.paths import FACTORY_ROOT
from factory.processes import engine
from factory.processes.records import Attempt, ProcessRun, command_identity
from factory.project.profile_io import bound_project_locations
from factory.review import (
    check_failure_origin,
    command_execution,
    cycle_runtime,
    decisions,
    followup_checks,
    group_actions,
    grouping,
    grouping_owner,
    mutations,
    prior_findings,
    report_behavior,
    reviewer_jobs,
    rule_package,
    selection,
    subject,
    test_context,
)
from factory.review.materials import CandidateMaterial
from factory.review.protocol import submission
from factory.review.protocol.artifact_io import load_object
from factory.review.protocol.contracts import UNIVERSAL_GATES, PacketSchema, wire_identity
from factory.review.protocol.diff import load_diff_context, patch_text
from factory.review.protocol.lenses import validate_lens
from factory.review.protocol.shapes import LocalSnapshot, ReviewReportRef
from factory.review.receipt_view import (
    mutation_attempt,
    receipt_history,
    receipt_map,
    receipt_metadata,
)
from factory.review.render_review_report import render_report_text
from factory.review.report_versions import REFERENCE, read_report, versioned_report
from factory.review.report_versions import ManagedReviewOwner as ManagedReviewOwner
from factory.review.review_policy import method_root
from factory.review.validate_review_protocol import validate_protocol
from factory.runtime.contracts import ReviewGrouping, ReviewMode
from factory.runtime.workflow_config import (
    check_config,
    default_profile,
    load_config,
    pool,
    review_mode,
)
from factory.runtime.workflow_core import graph_identity, lock, require


def identifier(name: str | Path) -> str:
    key = str(name)
    return (
        key
        if re.fullmatch(r"code-review-[0-9a-f]{28}", key)
        else engine.identifier("code-review", key)
    )


def record(name: str | Path) -> ProcessRun:
    run = current_database().processes.get(Path.cwd(), identifier(name))
    rule_package.pinned_policy(run)
    return run


def review_worker_slot(run: ProcessRun, node: str, parent: str, dispatch: str) -> None:
    _require_managed_parent(run, parent)
    attempt = engine.active(run, node, dispatch)
    require(attempt.status in {"reserved", "running", "unknown"}, "Review assignment is closed")
    control = control_directory()
    assert control is not None
    binding = read_binding(control)
    if binding.local_generation is not None:
        from factory.runtime.workflow import Ledger

        state = Ledger(binding.workspace).read()
        require(
            state["run_id"] == binding.run_id == parent
            and state["config"]["_path"] == str(binding_config(binding)),
            "Review worker differs from the bound parent Runtime",
        )
        check_config(state)
        config = state["config"]
    else:
        config = load_config(binding_config(binding))
    role = config["_defaults"].get(attempt.role)
    require(role, f"Configure a default {attempt.role} worker for isolated Review")
    assert role is not None
    request_worker(parent, attempt.dispatch, pool(config, role), review_id=run.run_id)


@dataclass(frozen=True)
class ManagedReviewJob:
    parent: str
    review_id: str
    snapshot_id: str
    node: str
    dispatch: str
    role: str
    generation: int

    @property
    def transport_node(self) -> str:
        return review_transport_node(self.review_id, self.node)

    @property
    def handle(self) -> str:
        return f"{self.parent}-{self.transport_node}-e{self.generation}"

    def operation(self, step: str) -> str:
        return graph_identity([asdict(self), step])


def _require_managed_parent(run: ProcessRun, parent: str) -> None:
    pinned = run.subject.get("implement_parent")
    require(
        pinned is None or pinned == parent,
        f"Review {run.run_id} belongs to another Implement run: {pinned}",
    )


def _managed_job(parent: str, run: ProcessRun, worker: Attempt) -> ManagedReviewJob:
    _require_managed_parent(run, parent)
    return ManagedReviewJob(
        parent,
        run.run_id,
        run.subject["manifest"]["snapshot_id"],
        worker.node,
        worker.dispatch,
        worker.role,
        worker.number - 1,
    )


def managed_review_state(root: Path, job: ManagedReviewJob) -> Attempt:
    return _managed_attempt(current_database().processes.get(root, job.review_id), job)


def _managed_attempt(run: ProcessRun, job: ManagedReviewJob) -> Attempt:
    worker = engine.active(run, job.node, job.dispatch)
    require(
        _managed_job(job.parent, run, worker) == job
        and {"managed_review": asdict(job)} in worker.evidence,
        "Protected Review assignment changed",
    )
    return worker


def managed_review_worker(
    root: Path, parent: str, review_id: str, dispatch: str
) -> tuple[ManagedReviewJob, Attempt] | None:
    run = current_database().processes.get(root, review_id)
    for attempts in run.state.attempts.values():
        for worker in attempts:
            if worker.dispatch == dispatch:
                job = _managed_job(parent, run, worker)
                require(
                    {"managed_review": asdict(job)} in worker.evidence,
                    "Review lease is not bound to this managed Runtime",
                )
                return job, worker
    return None


def native_review_unlaunched(
    root: Path, run: ProcessRun, owner: ManagedReviewOwner, worker: Attempt
) -> bool:
    require_owner(root, run, owner)
    job = _managed_job(owner.run_id, run, worker)
    # Native launch records the prompt before it starts the helper. The bound
    # handle in this route is just the name assigned to that future invocation.
    return (
        {"managed_review": asdict(job)} in worker.evidence
        and all(
            row.keys() <= {"managed_review", "managed_bound", "main_route"}
            for row in worker.evidence
        )
        and (
            (worker.status == "reserved" and worker.handle is None)
            or (
                worker.status == "running"
                and worker.handle == job.handle
                and {"managed_bound": {"handle": job.handle}} in worker.evidence
            )
        )
    )


def managed_review_submission(job: ManagedReviewJob) -> str:
    return {
        "managed-review-decision": "decision-submit",
        "managed-review-qa": "finish",
    }.get(job.node, "submit")


def managed_review_reply(root: Path, job: ManagedReviewJob, request: dict[str, Any]) -> object:
    require(
        set(request) == {"action", "review_id", "node", "dispatch", "handle", "submission", "value"}
        and request["action"] in ("review-submit", "review-read-test")
        and request["review_id"] == job.review_id
        and request["node"] == job.node
        and request["dispatch"] == job.dispatch
        and request["handle"] == job.handle
        and request["submission"] == managed_review_submission(job)
        and isinstance(request["value"], dict),
        "Protected Review reply differs from its role or ticket",
    )
    with chdir(root), mutation(root):
        if (control := control_directory()) is not None:
            require(read_binding(control).run_id == job.parent, "Review reply parent changed")
        run = record(job.review_id)
        subject.fresh(run.subject)
        if request["action"] == "review-read-test":
            return _managed_test_read(root, run, job, request["value"])
        return managed_review_checkpoint(root, job, "reply", request["value"])


def _managed_test_read(
    root: Path, run: ProcessRun, job: ManagedReviewJob, value: dict[str, Any]
) -> dict[str, Any]:
    from factory.runtime.implement_runtime import worker_response

    def require_reader(current: ProcessRun) -> None:
        worker = _managed_attempt(current, job)
        require(
            job.node == reviewer_jobs.MAIN
            and worker.status == "running"
            and worker.handle == job.handle
            and any("managed_prompt" in row for row in worker.evidence)
            and not any("managed_reply" in row for row in worker.evidence),
            "Read tests on the live main Review ticket before submitting",
        )
        cycle_runtime.require_green(current, current.subject["manifest"])

    # Replays also need a live reader. Persist only the receipt of a deliverable page.
    require_reader(run)
    page = test_context.read_test(run, value)
    worker_response(page)
    key = page["receipt"]
    receipt = grouping.state(run)["reads"][key]

    def apply(current: ProcessRun, _: engine.Offer) -> dict[str, Any]:
        require_reader(current)
        grouping.state(current)["reads"][key] = receipt
        return {"receipt": key}

    engine.change(
        root,
        "code-review",
        job.review_id,
        job.operation(f"read-test-{key}"),
        "worktree-read-test",
        receipt,
        apply,
    )
    return page


def _managed_question_checks(
    root: Path, run: ProcessRun, manifest: dict[str, Any]
) -> ProcessRun | None:
    for plan in cycle_runtime.plan_questions(run, manifest):
        if plan["action"] == "registered-check":
            try:
                followup_checks.execute(root, run, plan["question"]["id"], None, managed=True)
            except followup_checks.FollowupOutcomeUnknown:
                return None
    return record(run.run_id)


def _reconcile_managed_checks(
    root: Path, run: ProcessRun, manifest: dict[str, Any], parent: str, *, stopping: bool = False
) -> bool:
    review_id = run.run_id
    revision = run.subject["tool_revision"]
    for key, pending in run.state.facts.get("executing", {}).items():
        original = pending["request"]
        with lock(check_lock(root, review_id, key)):
            current = record(review_id)
            if key not in current.state.facts.get("executing", {}):
                continue
            require(current.state.facts["executing"][key] == pending, "Review check changed")
            recovered = command_execution.reconcile(
                root, manifest, key, original, revision=revision, abandon_unstarted=stopping
            )
            if recovered is None:
                return False
            recovered = command_execution.validate_current_receipt(
                root, manifest, key, original, revision, recovered
            )

            transition = graph_identity([review_id, original, "resume-check"])
            command = command_identity("reconcile-check", [key, original])

            def apply(
                current: ProcessRun,
                _: engine.Offer,
                receipt: dict[str, Any] = recovered,
                check_id: str = key,
                request_id: str = original,
                saved_transition: str = transition,
                saved_command: str = command,
            ) -> dict[str, Any]:
                _require_managed_parent(current, parent)
                return reconcile_check(
                    current, check_id, request_id, receipt, saved_transition, saved_command
                )

            with nullcontext(parent) if stopping else mutation(root) as active_parent:
                require(
                    active_parent in {None, parent}, "Review check differs from the bound Runtime"
                )
                engine.change(
                    root,
                    "code-review",
                    review_id,
                    transition,
                    "reconcile-check",
                    [key, original],
                    apply,
                )
    return True


def recover_managed_review_checks(
    root: Path, owner: ManagedReviewOwner, *, stopping: bool = False
) -> None:
    """Import original receipts. Stopping requires the caller's held Receiver stop lock."""
    if stopping:
        control = control_directory()
        require(control is not None, "Missing Runtime stop binding")
        assert control is not None
        binding = read_binding(control)
        require(
            binding.run_id == owner.run_id
            and Path(binding.workspace) == root
            and (control / "stop.json").is_file(),
            "Review check cessation needs the original Runtime stop",
        )
    with chdir(root):
        run = record(owner.review_id)
        require_owner(root, run, owner)
        if not (run.state.facts.get("executing") or run.state.facts.get("followup_executing")):
            return
        require(engine.handlers() == run.handlers, "Registered process handlers changed")
        if not _reconcile_managed_checks(
            root, run, subject.fresh(run.subject), owner.run_id, stopping=stopping
        ):
            return
        run = record(owner.review_id)
        for question_id in run.state.facts.get("followup_executing", {}):
            try:
                followup_checks.execute(
                    root, run, question_id, None, reconcile_only=True, stopping=stopping
                )
            except followup_checks.FollowupOutcomeUnknown:
                continue


def managed_review_job(root: Path, parent: str, review_id: str) -> ManagedReviewJob | None:
    """Run ready coordinator checks and reserve one original Review process ticket."""
    with chdir(root):
        run = record(review_id)
        _require_managed_parent(run, parent)
        if control := control_directory():
            binding = read_binding(control)
            require(
                binding.run_id == parent and Path(binding.workspace) == root,
                "Review activation differs from the active Implement run",
            )
            require(
                binding.local_generation is None or run.subject.get("implement_parent") == parent,
                "Installed managed Review requires its captured Implement owner",
            )
        if run.state.terminal or run.state.facts.get("managed_review_blocker"):
            return None
        require(engine.handlers() == run.handlers, "Registered process handlers changed")
        manifest = subject.fresh(run.subject)
        for workers in run.state.attempts.values():
            for worker in workers[-1:]:
                if worker.status in {"reserved", "running", "unknown"}:
                    job = _managed_job(parent, run, worker)
                    managed_review_state(root, job)
                    # Existing sessions must remain addressable for reconciliation.
                    if (
                        worker.status == "reserved"
                        and not any("managed_create" in row for row in worker.evidence)
                        and not cycle_runtime.checks_green(run, manifest)
                    ):
                        return None
                    return job
        if run.state.facts.get("executing"):
            if not _reconcile_managed_checks(root, run, manifest, parent):
                return None
            return managed_review_job(root, parent, review_id)
        known = cycle_runtime.receipts(run)
        progress = cycle_runtime.check_progress(run, manifest)
        for command in manifest["checks"]:
            key = command["id"]
            if key in known or key not in progress.ready:
                continue
            check(
                review_id, key, "worktree-check-" + graph_identity([review_id, key]), managed=True
            )
            return managed_review_job(root, parent, review_id)
        if not progress.green:
            return None
        if ensure_rule_stage(run)["status"] != "READY":
            return None
        refreshed = record(review_id)
        ready = _managed_question_checks(root, refreshed, subject.fresh(refreshed.subject))
        if ready is None:
            return None
        run = ready
        offer = cycle_runtime.managed_offer(
            run, subject.fresh(run.subject), qa_ready=select(run, "verification").action == "finish"
        )
        if offer is None:
            return None
        existing = run.state.attempts.get(offer.action, [])
        if offer.action.startswith("managed-review-") and existing:
            return None
        key = graph_identity([review_id, offer.action, len(existing) + 1])

        def reserve(current: ProcessRun, _: engine.Offer) -> dict[str, Any]:
            _require_managed_parent(current, parent)
            current_manifest = subject.fresh(current.subject)
            require(
                cycle_runtime.managed_offer(
                    current,
                    current_manifest,
                    qa_ready=select(current, "verification").action == "finish",
                )
                == offer,
                "Managed Review readiness changed",
            )
            if offer.action.startswith("managed-review-"):
                engine.claim(current, offer, max_attempts=1)
            else:
                cycle_runtime.worker_action(
                    current,
                    current_manifest,
                    argparse.Namespace(action="assignment", id=offer.action),
                    {},
                    managed=True,
                )
            worker = current.state.attempts[offer.action][-1]
            job = _managed_job(parent, current, worker)
            worker.evidence.append({"managed_review": asdict(job)})
            return asdict(job)

        with reservation(root), mutation(root) as active_parent:
            require(
                active_parent in {None, parent},
                "Review reservation differs from the active Implement run",
            )
            result = engine.change(
                root, "code-review", review_id, key, "worktree-assignment", parent, reserve
            )
        return ManagedReviewJob(**result)


def _require_managed_main_reply(errors: list[str]) -> None:
    if any(
        error.startswith(("Test context decisions must be keyed", "Record the test's relation"))
        for error in errors
    ):
        raise ValueError("Invalid managed Review test context")
    if any(
        error.startswith(("Read the changed test fragments", "Read the entire deleted test source"))
        for error in errors
    ):
        raise ValueError("Missing managed Review test reading receipts")
    if any("Invalid evidence" in error for error in errors):
        raise ValueError("Invalid managed Review evidence")
    require(not errors, "Invalid managed Review reply")


def _seal_managed_review(
    run: ProcessRun, worker: Attempt, job: ManagedReviewJob, value: dict[str, Any]
) -> None:
    """Cessation is durable even when the reply has lost its authority."""
    require(
        isinstance(value.get("proof_id"), str)
        and re.fullmatch(r"[0-9a-f]{64}", value["proof_id"]) is not None
        and value.get("operation_key") in {job.operation("create"), job.operation("prompt")},
        "Review worker cessation is unproved",
    )
    reply = next(
        (fact["managed_reply"] for fact in worker.evidence if "managed_reply" in fact), None
    )
    blocker = None
    if reply is None or value.get("stop"):
        blocker = "Review stopped before a qualified reply was applied"
    elif not cycle_runtime.checks_green(run, run.subject["manifest"]):
        blocker = "Review command receipts changed before the reply could be applied"
    if blocker:
        worker.status, worker.outcome = "failed", "INCOMPLETE"
        run.state.facts["managed_review_blocker"] = {
            "dispatch": job.dispatch,
            "reason": blocker,
        }
        return
    assert reply is not None
    manifest = subject.fresh(run.subject)
    if job.node == "managed-review-decision":
        decisions.record_decisions(run, manifest, reply, managed=True)
        worker.status, worker.outcome = "done", "COMPLETE"
    elif job.node == "managed-review-qa":
        worker.status, worker.outcome = "done", "COMPLETE"
        publish_qa(run, manifest, reply)
    else:
        cycle_runtime.worker_action(
            run,
            manifest,
            argparse.Namespace(
                action="submit",
                id=job.node,
                dispatch=job.dispatch,
                handle=job.handle,
            ),
            reply,
            managed=True,
        )


def managed_review_checkpoint(
    root: Path,
    job: ManagedReviewJob,
    step: str,
    value: dict[str, Any],
) -> dict[str, Any]:
    """Commit a protected transport fact or apply its sealed semantic reply exactly once."""
    require(
        step in {"create", "show", "bound", "set-effort", "prompt", "reply", "unstarted", "sealed"},
        "Unknown protected Review checkpoint",
    )
    key = graph_identity([asdict(job), step])

    def apply(run: ProcessRun, _: engine.Offer) -> dict[str, Any]:
        worker = _managed_attempt(run, job)
        if step in {"create", "prompt"}:
            cycle_runtime.require_green(run, run.subject["manifest"])
        elif step == "bound":
            require(
                worker.status == "reserved" and value == {"handle": job.handle},
                "Review bind differs",
            )
            if job.node.startswith("managed-review-"):
                worker.handle, worker.status = job.handle, "running"
            else:
                cycle_runtime.worker_action(
                    run,
                    subject.fresh(run.subject),
                    argparse.Namespace(
                        action="bind",
                        id=job.node,
                        dispatch=job.dispatch,
                        handle=job.handle,
                        evidence="New qualified physical session after observed cessation",
                    ),
                    {},
                    managed=True,
                )
        elif step == "reply":
            require(
                worker.status == "running"
                and worker.handle == job.handle
                and any("managed_prompt" in row for row in worker.evidence),
                "Review cannot submit before the bound prompt intent",
            )
            if job.node == "managed-review-decision":
                with chdir(root):
                    try:
                        decisions.record_decisions(
                            deepcopy(run), subject.fresh(run.subject), value, managed=True
                        )
                    except ValueError:
                        raise ValueError(
                            "Invalid managed Decision reply: follow submission_schema and "
                            "submission_instructions, then resubmit on the same dispatch"
                        ) from None
            elif worker.role == "reviewer":
                with chdir(root):
                    try:
                        checked = cycle_runtime.worker_action(
                            deepcopy(run),
                            subject.fresh(run.subject),
                            argparse.Namespace(
                                action="submit",
                                id=job.node,
                                dispatch=job.dispatch,
                                handle=job.handle,
                            ),
                            deepcopy(value),
                            managed=True,
                        )
                    except ValueError as exc:
                        raise ValueError("Invalid managed Review reply") from exc
                _require_managed_main_reply(checked["errors"])
            elif job.node == "managed-review-qa":
                preview = deepcopy(run)
                preview_worker = engine.active(preview, job.node, job.dispatch)
                preview_worker.status, preview_worker.outcome = "done", "COMPLETE"
                with chdir(root):
                    try:
                        checked = publish_qa(
                            preview, subject.fresh(preview.subject), deepcopy(value)
                        )
                    except ValueError as exc:
                        if str(exc) == "source evidence does not resolve to changed diff line":
                            raise ValueError("Invalid managed QA resolution evidence") from exc
                        raise ValueError("Invalid managed QA reply") from exc
                errors = checked.get("errors", [])
                if any(error.startswith("qa: effects[") for error in errors):
                    raise ValueError("Invalid managed QA effect evidence")
                if any(error.startswith(("qa:", "Invalid qa", "verdict:")) for error in errors):
                    raise ValueError("Invalid managed QA reply")
        elif step == "unstarted":
            require(
                worker.status == "reserved"
                and not any("managed_create" in row for row in worker.evidence),
                "Review launch may already have occurred",
            )
            worker.status, worker.outcome = "failed", "INCOMPLETE"
            run.state.facts["managed_review_blocker"] = {
                "dispatch": job.dispatch,
                "reason": "Review stopped before its launch intent",
            }
        elif step == "sealed":
            _seal_managed_review(run, worker, job, value)
        worker.evidence.append({f"managed_{step}": value})
        return {"dispatch": job.dispatch, "status": worker.status}

    return engine.change(root, "code-review", job.review_id, key, f"worktree-{step}", value, apply)


def _source_evidence_locations(diff: dict[str, Any], allowed: set[str]) -> list[dict[str, Any]]:
    """List all eligible changed lines as inclusive ranges, grouped by path and side."""
    locations: list[dict[str, Any]] = []
    for side in ("old", "new"):
        for path, line in sorted(diff[side]):
            if path not in allowed:
                continue
            if not locations or (locations[-1]["path"], locations[-1]["side"]) != (path, side):
                locations.append({"path": path, "side": side, "ranges": []})
            ranges = locations[-1]["ranges"]
            if ranges and ranges[-1][1] + 1 == line:
                ranges[-1][1] = line
            else:
                ranges.append([line, line])
    return locations


def _accepted_test_context(run: ProcessRun) -> list[dict[str, Any]]:
    main = cycle_runtime.current_main(run)
    if main is None:
        return []
    reply: dict[str, Any] = next(
        (row["managed_reply"] for row in main.evidence if "managed_reply" in row), {}
    )
    decisions = reply.get("test_context", {})
    return [
        {
            "operation": number,
            "path": path,
            "relation": decision["relation"],
            "reason": str(decision["reason"]),
        }
        for number, path in test_context.context_tests(run).items()
        if (decision := decisions.get(str(number))) is not None
    ]


def managed_review_packet(
    root: Path, job: ManagedReviewJob, *, tool_enabled: bool = True
) -> dict[str, Any]:
    worker = managed_review_state(root, job)
    require(
        worker.status == "running" and worker.handle == job.handle,
        "Review needs a live bound session",
    )
    run = current_database().processes.get(root, job.review_id)
    with chdir(root):
        manifest = subject.fresh(run.subject)
        cycle_runtime.require_green(run, manifest)
        packet = cycle_runtime.managed_packet(run, manifest, worker)
        if job.node == reviewer_jobs.MAIN:
            packet["evidence_instructions"] = (
                "Use only fields from submission_schema.$defs.Evidence. "
                "snapshot_id belongs to each direction result, never to an evidence object."
            )
            if manifest.get("followup_checks"):
                packet["registered_followup_questions"] = {
                    "checks": [
                        {"id": row["id"], "method": row["method"]}
                        for row in manifest["followup_checks"]
                    ],
                    "instruction": (
                        "For a necessary test use submission_schema.properties.questions. "
                        "Pair each question with an open assessment "
                        "with need execution and bind test_subject to the original check, stage "
                        "and exact test, naming the applicable registered followup_check_id."
                    ),
                }
            if operations := list(test_context.context_tests(run)):
                packet["test_context_submission"] = {
                    "operations": operations,
                    "instruction": (
                        "Alongside reports, submit a top-level test_context object keyed by "
                        "each listed operation number as a JSON string. Each entry needs "
                        "relation (explained or unclear) and a nonempty reason. Use the "
                        "numbered context_tests in reading to identify each test. An unclear "
                        "relation also requires bound receipts for the changed test fragments."
                    ),
                }
            packet["submission_schema"] = submission.main_schema(
                operations,
                questions=bool(manifest.get("followup_checks")),
            )
            packet["universal_gates"] = {
                lens: [gate for gate in gates if gate in UNIVERSAL_GATES[lens]]
                for lens, gates in packet["directions"].items()
            }
            packet["submission_instructions"] = (
                "Follow submission_schema. In reports submit one COMPLETE result per "
                "assigned direction. Copy its identity fields from this packet. "
                "Cover each assigned gate once. "
                "PASS and FINDING require valid evidence, NOT_RUN and NOT_APPLICABLE require "
                "a reason, and FINDING requires a corresponding finding. Universal gates listed by "
                "direction cannot be NOT_APPLICABLE: completion requires evidence-backed PASS "
                "or FINDING. Other assigned gates may be NOT_APPLICABLE with a reason. "
                "NOT_RUN leaves the review incomplete; when grounded requirements are absent, "
                "SYS-INTENT must be NOT_RUN with a reason. "
                "For a finding on a changed text line, including SYS-INTENT, omit kind and "
                "provide path and line matching the verified source evidence. For a genuinely "
                "absent implementation use kind: missing-requirement, null path and line, "
                "a documented investigation, and evidence of the requirement and investigation. "
                "For inspection evidence without a quote, cite a line within the pinned "
                "source_evidence for that path. For an authorized pinned candidate file "
                "outside source_evidence, include a quote matching the cited line on the "
                "specified side. The side defaults to new. "
                "Add questions only when applicable. On rejection correct the body "
                "and resubmit on the same dispatch."
            )
            catalog = packet.get("reading", {})
            if operations or any(
                row["role"] == "test" and row["kind"] == "delete"
                for section in ("primary", "context_tests")
                for row in catalog.get(section, [])
            ):
                command = (
                    "Use factory_dispatch with action read_test and value like "
                    '{"operation":1,"side":"old","start":1}. Set side to old or new.'
                    if tool_enabled
                    else f"Use .factory/tooling/bin/cli review run group-read --run {job.review_id} "
                    f"--id {job.node} --dispatch {job.dispatch} --handle {job.handle} "
                    "--operation NUMBER --side SIDE --start 1. Set SIDE to old or new."
                )
                packet["test_reading"] = (
                    "Read every changed test fragment for unclear relations and the full old "
                    "source of each deleted test before submission. "
                    f"{command} Use the operation number in reading. Continue from next_start until null. "
                    "Use end to bound a range or limit to request fewer lines."
                )
        elif worker.role == "reviewer":
            packet["answer_schema"] = reviewer_jobs.ANSWER.json_schema(
                schema_generator=PacketSchema
            )
        elif job.node == "managed-review-qa" and manifest.get("mode") != "feature":
            reader = (
                CandidateMaterial(run, Path.cwd()).text if "rules_policy" in run.subject else None
            )
            diff, errors = load_diff_context(manifest, read_source=reader)
            require(not errors, "Review diff evidence is unavailable")
            selection = manifest.get("selection")
            allowed = (
                {
                    path
                    for row in selection
                    if row["role"] != "excluded"
                    for path in (row["old"], row["new"])
                    if path
                }
                if selection is not None
                else set(manifest["scope_files"])
            )
            packet["source_evidence_locations"] = _source_evidence_locations(diff, allowed)
            packet["source_evidence_instructions"] = (
                "For changed lines use kind=source with a listed path, side and line in its "
                "inclusive ranges. For kind=inspection cite a line in source_evidence or "
                "include a matching quote from the authorized pinned side (default new). "
                "Resolutions need new-side source or other current-candidate evidence."
            )
        if job.node == "managed-review-qa":
            packet["submission_schema"] = submission.qa_schema()
            packet["submission_instructions"] = (
                "Submit QA per submission_schema. Copy all required identity fields from "
                "this packet. Set code_verdict to APPROVE, NEEDS_WORK or RETHINK "
                "(include semantic_gap for RETHINK). Retained high or critical findings "
                "preclude APPROVE. Supply evidence for applicable findings, "
                "dismissals, resolutions, overrides, merges and effects. Decision definitions "
                "and route are context only. On rejection correct and resubmit on this dispatch."
            )
        if job.node == "managed-review-qa" and (accepted := _accepted_test_context(run)):
            packet["reviewer_test_context"] = accepted
        return packet


def initialize(
    request: Path,
    name: str | Path,
    *,
    depth: ReviewMode | None = None,
    previous_report: ReviewReportRef | None = None,
) -> dict[str, Any]:
    return initialize_request(
        load_object(request), name, depth=depth, previous_report=previous_report
    )


def initialize_request(
    raw: dict[str, Any],
    name: str | Path,
    *,
    candidate: LocalSnapshot | None = None,
    mode: ReviewMode | None = None,
    depth: ReviewMode | None = None,
    preferred_author: dict[str, str] | None = None,
    grouping_limits: ReviewGrouping | None = None,
    previous_report: ReviewReportRef | None = None,
    owner: ManagedReviewOwner | None = None,
) -> dict[str, Any]:
    root = Path.cwd()
    factory_root = method_root(root, FACTORY_ROOT)
    run_id = identifier(name)
    if owner is not None:
        require(str(name) == owner.key, "Review intake differs from the owning parent request")
    repo = current_database().processes
    request_hash = graph_identity(
        {"input": raw, "owner_depth": depth, "previous_report": previous_report}
    )
    if repo.exists(root, run_id):
        run = record(run_id)
        require(
            run.subject["request_hash"] == request_hash,
            "Review intake already binds a different subject",
        )
        if owner is not None:
            require_owner(root, run, owner)
        if raw.get("mode") == "local":
            stored = subject.fresh(run.subject)["local_snapshot"]
            require(candidate is None or stored == candidate, "Review intake candidate differs")
        elif bound_project_locations(root) is not None:
            subject.fresh(run.subject)
    else:
        require(run_id != str(name), "Unknown review ID; use a new intake name")
        intake = {**raw, "review_id": run_id}
        captured = subject.capture(
            intake, factory_root, candidate=candidate, grouping=grouping_limits
        )
        command_execution.require_check_capabilities(captured["manifest"])
        captured["request_hash"] = request_hash
        if owner is not None:
            require(
                captured["manifest"]["snapshot_id"] == owner.snapshot_id,
                "Review intake differs from the owning parent snapshot",
            )
            captured["implement_parent"] = owner.run_id
        captured["review_mode"] = mode or review_mode(factory_root / "factory.yaml")
        captured["review_depth"] = depth or "auto"
        captured["mutation_author_requirements"] = {
            "profile": preferred_author["profile"]
            if preferred_author
            else default_profile(factory_root / "factory.yaml", "implementer"),
            "instructions": preferred_author["instructions"]
            if preferred_author
            else graph_identity(captured["files"]),
            "context": preferred_author["context"]
            if preferred_author
            else graph_identity(captured["manifest"]["context"]),
        }
        if preferred_author is not None:
            captured["preferred_mutation_author"] = preferred_author
        if previous_report is not None:
            prior = read_report(repo, root, previous_report)
            require(
                prior["snapshot_id"] != captured["manifest"]["snapshot_id"]
                or prior.get("rules_policy_id") != captured.get("rules_policy", {}).get("id"),
                "Use follow-up on the same Review for an unchanged snapshot",
            )
            work = prior_review_work(previous_report, prior)
            work["mutation_rechecks"] = prior_findings.restrict_mutations(
                captured, work["mutation_rechecks"]
            )
            reading = prior_findings.prior_reading(repo, root, previous_report, prior, captured)
            if any(item.get("withheld") for item in work["mutation_rechecks"].values()):
                reading.update(prior_reference_visible=False, last_read=None, recheck_diff=None)
            captured["previous_review"] = {**work, **reading}
        definitions = subject.accepted_graph(factory_root, captured["tool_revision"])
        if captured.get("method_pin") is not None:
            subject.fresh(captured)
        run = engine.start(
            root,
            "code-review",
            str(name),
            captured,
            factory_root / "graphs",
            definitions=definitions,
        )
    return {"run_id": run.run_id, **inspect(run, run.subject["manifest"])}


def prior_review_work(reference: ReviewReportRef, report: dict[str, Any]) -> dict[str, Any]:
    mutation = report.get("mutation", {})
    rechecks = dict(report.get("required_mutation_rechecks", {}))
    for key in mutation.get("defects", []):
        row = mutation["scenarios"][key]
        rechecks[key] = {"scenario": row["scenario"], "patch": row["patch"]}
    return {
        "reference": reference,
        "blockers": report.get("blocking_finding_ids", []),
        "mutation_rechecks": rechecks,
    }


def apply_previous_work(
    report: dict[str, Any],
    manifest: dict[str, Any],
    previous: dict[str, Any],
    mutation: dict[str, Any],
    resolutions: object,
    run: ProcessRun,
) -> dict[str, Any]:
    current = mutation["scenarios"]
    required = {
        key: work
        for key, work in previous["mutation_rechecks"].items()
        if work.get("withheld")
        or key not in current
        or not mutation_recheck_passed(work["scenario"], current[key])
    }
    open_findings, recorded = prior_findings.resolved_findings(
        manifest,
        cycle_runtime.receipts(run),
        previous,
        resolutions,
        read_source=CandidateMaterial(run, Path.cwd()).text
        if "rules_policy" in run.subject
        else None,
    )
    value = {
        **report,
        **prior_findings.blocked_metadata(previous),
        "open_prior_findings": open_findings,
        "finding_resolutions": recorded,
        "required_mutation_rechecks": required,
        "recheck_summary": prior_findings.comparison(report, previous, open_findings, recorded),
    }
    if open_findings and report["code_verdict"] in {None, "APPROVE"}:
        value = cycle_runtime.incomplete_result(
            value, manifest, "Prior findings need current-candidate dispositions"
        )
    if required and report["code_verdict"] in {None, "APPROVE"}:
        return cycle_runtime.incomplete_result(
            value,
            manifest,
            "A prior test-sensitivity finding needs evidence on the current candidate",
        )
    return value


def mutation_recheck_passed(original: dict[str, Any], result: dict[str, Any]) -> bool:
    current = result["scenario"]
    return (
        result["outcome"] == "detected"
        and (result.get("conclusion") or {}).get("outcome") == "sufficient"
        and all(
            current[key] == original[key]
            for key in (
                "finding_id",
                "requirement_id",
                "required_level",
                "expectation_source",
                "expected",
                "trigger",
                "activated",
            )
        )
    )


def prepare_rule_stage(run: ProcessRun, manifest: dict[str, Any]) -> dict[str, Any]:
    cycle_runtime.require_green(run, manifest)
    if "rule_package" in run.state.facts:
        return rule_stage_result(run)
    package = rule_package.prepare(run, Path.cwd(), manifest)
    if package["status"] == "READY" and manifest["scope_files"]:
        grouping.prepare(
            run,
            [
                {
                    key: row[key]
                    for key in ("id", "role", "kind", "old", "new", "additions", "deletions")
                }
                for row in manifest["selection"]
            ],
            run.subject["review_grouping"],
            manifest["snapshot_id"],
            diff=patch_text(manifest),
        )
        if previous := run.subject.get("previous_review"):
            prior = current_database().processes.get(Path.cwd(), previous["reference"]["review_id"])
            same_policy = (
                prior.subject.get("rules_policy", {}).get("id") == run.subject["rules_policy"]["id"]
            )
            earlier = prior.subject["manifest"].get("local_snapshot", {}).get("files", {})
            later = manifest.get("local_snapshot", {}).get("files", {})
            equivalent = {
                row["id"]
                for row in manifest["selection"]
                if row["role"] != "excluded"
                and all(
                    path is None
                    or (path in earlier and path in later and earlier[path] == later[path])
                    for path in (row["old"], row["new"])
                )
            }
            grouping.recheck_layout(
                run, prior, same_policy=same_policy, equivalent_operations=equivalent
            )
        return {"status": "READY", "calls": package["calls"]}
    checks = cycle_runtime.receipts(run)
    value: dict[str, Any] = {
        **wire_identity(manifest),
        "rules_policy_id": run.subject["rules_policy"]["id"],
        "findings": [],
        "file_coverage": {},
        "check_receipts": receipt_map(checks),
        "tool_statuses": {key: item["status"] for key, item in checks.items()},
        "selection_summary": selection.counts(manifest["selection"]),
        "excluded_operations": [row for row in manifest["selection"] if row["role"] == "excluded"],
    }
    if package["status"] == "READY":
        value.update(
            pipeline_status="COMPLETE",
            code_verdict="APPROVE",
            semantic_gap=None,
            completed_stage="empty_scope",
            decision_route=decisions.decision_route(run),
            blocking_finding_ids=[],
            gate_result=core_result(
                "code-review.complete",
                run.run_id,
                manifest["project_policy"]["sha256"],
                digest(value),
                [
                    evidence(
                        "review-protocol",
                        "PASS",
                        "No permitted Review operations",
                        [manifest["snapshot_id"]],
                    )
                ],
            ),
        )
    else:
        value["rules_error"] = package["reason"]
        value = cycle_runtime.incomplete_result(value, manifest, package["reason"])
    if previous := run.subject.get("previous_review"):
        value = apply_previous_work(value, manifest, previous, {"scenarios": {}}, [], run)
    publications = run.state.facts.setdefault("final", [])
    if not publications or publications[-1]["result"] != value:
        publications.append({"qa": None, "result": value})
    if value["pipeline_status"] == "COMPLETE":
        run.state.terminal = "completed"
        run.state.phase = "archived"
    return {
        "status": value["pipeline_status"],
        "report_ref": versioned_report(run)[0],
        **({"reason": package["reason"]} if "reason" in package else {}),
    }


def rule_stage_result(run: ProcessRun) -> dict[str, Any]:
    if run.subject["manifest"]["scope_files"]:
        return {"status": "READY"}
    reference, report = versioned_report(run)
    return {"status": report["pipeline_status"], "report_ref": reference}


def ensure_rule_stage(saved: ProcessRun) -> dict[str, Any]:
    if saved.state.terminal:
        return {"status": "COMPLETE", "report_ref": versioned_report(saved)[0]}
    if "rule_package" in saved.state.facts:
        if saved.subject.get("method_pin") is not None:
            subject.fresh(saved.subject)
        return rule_stage_result(saved)

    def apply(current: ProcessRun, _: engine.Offer) -> dict[str, Any]:
        return prepare_rule_stage(current, subject.fresh(current.subject))

    return engine.change(
        Path.cwd(), "code-review", saved.run_id, uuid4().hex, "prepare-rules", {}, apply
    )


def group_state(run: ProcessRun) -> dict[str, Any]:
    saved = grouping.get(run)
    if saved is None:
        return {}
    result: dict[str, Any] = {"owner_questions": grouping_owner.status(run, saved["checkpoints"])}
    if progress := grouping.status(run):
        if (
            progress["completed"] == progress["total"]
            and not grouping.closure_errors(run)
            and run.state.facts.get("reports")
            and not run.state.terminal
        ):
            progress["text"] += ". Идёт проверка QA"
        result["group_progress"] = progress
    return result


def inspect(run: ProcessRun, manifest: dict[str, Any]) -> dict[str, Any]:
    facts = run.state.facts
    checks = facts.get("checks", {})
    progress = cycle_runtime.check_progress(run, manifest, history=bool(run.state.terminal))
    counts, errors = progress.counts, progress.errors
    diff, issues = load_diff_context(manifest, read_source=CandidateMaterial(run, Path.cwd()).text)
    registry = {a["id"]: a["criteria"] for a in manifest["assignments"]}
    reviewers = {}
    for direction in registry:
        reports = facts.get("reports", {}).get(direction, [])
        failures = (
            validate_lens(reports[-1], manifest, diff, counts, registry)[2] if reports else []
        )
        reviewers[direction] = {
            "status": "PENDING" if not reports else "FAILED" if failures else "COMPLETE",
            "errors": failures,
        }
    commands = []
    if run.state.terminal:
        commands.append(
            [
                "review",
                "run",
                "report" if run.state.terminal == "completed" else "history",
                "--run",
                run.run_id,
            ]
        )
    else:
        if "rules_policy" in run.subject and "rule_package" not in facts and progress.green:
            commands.append(["review", "run", "prepare-rules", "--run", run.run_id])
        elif progress.green and manifest["scope_files"]:
            commands.extend(cycle_runtime.pending_commands(run, manifest, ["review", "run"]))
        for check in manifest["checks"]:
            key = check["id"]
            history = checks.get(key, [])
            if pending := facts.get("executing", {}).get(key):
                commands.append(
                    [
                        "review",
                        "run",
                        "reconcile-check",
                        "--id",
                        key,
                        "--run",
                        run.run_id,
                        "--original-request",
                        pending["request"],
                        "--evidence",
                        "CONFIRMED_STOP",
                        "--request",
                        "REQUEST_ID",
                    ]
                )
                continue
            if history and history[-1]["status"] == "FAIL":
                if history[-1]["attempt_id"] not in facts.get("check_failure_origins", {}):
                    commands.append(
                        ["review", "run", "diagnose-check", "--run", run.run_id, "--id", key]
                    )
                continue
            if len(history) >= 2:
                continue
            if history and history[-1]["status"] not in {"BLOCKED", "NOT_RUN"}:
                continue
            if key in progress.ready and select(run, "command").action == "check":
                commands.append(
                    [
                        "review",
                        "run",
                        "check",
                        "--id",
                        key,
                        "--run",
                        run.run_id,
                        "--request",
                        "REQUEST_ID",
                    ]
                )
        if (
            facts.get("reports")
            and not facts.get("executing")
            and select(run, "verification").action == "finish"
        ):
            commands.append(
                [
                    "review",
                    "run",
                    "finish",
                    "--run",
                    run.run_id,
                    "--input",
                    "QA_FILE",
                    "--request",
                    "REQUEST_ID",
                ]
            )
    return {
        "commands": commands,
        "reviewers": reviewers,
        "source_errors": issues,
        "check_errors": errors,
        "checks": {
            c["id"]: "BLOCKED"
            if c["id"] in progress.stale
            else checks[c["id"]][-1]["status"]
            if c["id"] in checks
            else "PENDING"
            for c in manifest["checks"]
        },
        "outstanding_checks": facts.get("executing", {}),
        "terminal": run.state.terminal,
        **(
            {"reason": facts["reason"], "cancelled_by": facts["cancelled_by"]}
            if run.state.terminal == "cancelled"
            else {}
        ),
        "decision_route": decisions.decision_route(run),
        "questions": cycle_runtime.plan_questions(run, manifest),
        **(
            {"managed_review_blocker": facts["managed_review_blocker"]}
            if facts.get("managed_review_blocker")
            else {}
        ),
        **group_state(run),
        **(
            {
                "selection_summary": selection.counts(manifest["selection"]),
                "rule_status": "READY"
                if facts.get("rule_package")
                else "INCOMPLETE"
                if facts.get("rule_error")
                else "PENDING",
                "rule_error": facts.get("rule_error"),
            }
            if "selection" in manifest
            else {}
        ),
        **({"mutation": mutations.status(run, manifest)} if mutations.active(run) else {}),
        **(
            {"snapshot_id": local["id"], "candidate_files": local["files"]}
            if (local := manifest.get("local_snapshot")) is not None
            else {}
        ),
    }


def select(run: ProcessRun, phase: str) -> engine.Offer:
    focused = run.model_copy(update={"state": run.state.model_copy(update={"phase": phase})})
    return engine.resolve(focused)


def check_lock(root: Path, run_id: str, key: str) -> Path:
    return storage_file(root, f".factory/memory/review-logs/{run_id}/{graph_identity(key)}.lock")


def check(name: str, key: str, request: str, *, managed: bool = False) -> dict[str, Any]:
    root = Path.cwd()
    run_id = identifier(name)
    with lock(check_lock(root, run_id, key)):
        run = record(run_id)
        with command_execution.project_checks(
            root, run.subject["manifest"], key, request
        ) as marker:
            checked = execute_check(root, run_id, key, request, marker=marker, managed=managed)
            return receipt_metadata(checked)


def execute_check(
    root: Path, run_id: str, key: str, request: str, *, marker: Path, managed: bool = False
) -> dict[str, Any]:
    repo = current_database().processes

    def reserve(run: ProcessRun, _: engine.Offer) -> dict[str, Any]:
        manifest = subject.fresh(run.subject)
        require(select(run, "command").action == "check", "Project checks are unavailable")
        commands = {c["id"]: c for c in manifest["checks"]}
        require(key in commands, "Unknown check")
        command_execution.require_check_capabilities(manifest, key)
        facts = run.state.facts
        active = facts.setdefault("executing", {})
        require(
            key not in active,
            "An interrupted check has unknown outcome; reconcile the original execution",
        )
        previous = facts.get("checks", {}).get(key, [])
        require(len(previous) < 2, "recovery exhausted; retain partial results")
        require(
            not previous or previous[-1]["status"] in {"BLOCKED", "NOT_RUN"},
            "Completed command cannot be rerun",
        )
        progress = cycle_runtime.check_progress(run, manifest, before=key)
        require(
            key in progress.ready,
            "; ".join(progress.stale.values()) or "Check dependency has no current PASS",
        )
        active[key] = {"request": request, "attempt": len(previous) + 1}
        return dict(active[key])

    inputs = {"check": key}
    # Claim once before side effects. A second caller must observe an unknown owner until the receipt commits.
    owner = uuid4().hex

    def claim_command(run: ProcessRun, selected: engine.Offer) -> dict[str, Any]:
        reserved = reserve(run, selected)
        reserved["owner"] = owner
        return reserved

    with reservation(root), mutation(root) if managed else nullcontext():
        receipt = engine.change(
            root, "code-review", run_id, request, "reserve-check", inputs, claim_command
        )
    run = repo.get(root, run_id)
    finish_key = "internal:review-check:" + graph_identity(request)
    finished = repo.receipt(root, run_id, finish_key, graph_identity(["check", inputs]))
    if finished is not None:
        return finished
    if reconciled := run.state.facts.get("check_reconciliations", {}).get(request):
        return dict(reconciled)
    require(
        receipt["owner"] == owner,
        "An interrupted check has unknown outcome; reconcile the original execution",
    )
    manifest = subject.fresh(run.subject)
    prior = cycle_runtime.receipts(run).get(key)
    with runtime_use(root):
        value = command_execution.run_check(
            root,
            manifest,
            key,
            request,
            marker=marker,
            revision=run.subject["tool_revision"],
            prior=prior,
        )

    def finish(record: ProcessRun, _: engine.Offer) -> dict[str, Any]:
        facts = record.state.facts
        require(facts["executing"][key]["request"] == request, "Different pending check")
        del facts["executing"][key]
        facts.setdefault("checks", {}).setdefault(key, []).append(value)
        cycle_runtime.publish_check_stop(record, manifest, value)
        return value

    result = engine.change(root, "code-review", run_id, finish_key, "check", inputs, finish)
    subject.fresh(run.subject)
    return result


def reconcile_check(
    run: ProcessRun,
    key: str,
    original: str | None,
    recovered: dict[str, Any],
    transition: str,
    command: str,
) -> dict[str, Any]:
    facts = run.state.facts
    pending = facts.get("executing", {}).get(key)
    require(pending and original == pending["request"], "Identify the original command execution")
    del facts["executing"][key]
    facts.setdefault("checks", {}).setdefault(key, []).append(recovered)
    facts.setdefault("check_reconciliations", {})[original] = recovered
    facts.setdefault("check_reconciliation_transitions", {})[original] = {
        "request_id": transition,
        "command": command,
    }
    cycle_runtime.publish_check_stop(run, run.subject["manifest"], recovered)
    return recovered


def diagnose_check(run: ProcessRun, key: str, stopped: str | None) -> dict[str, Any]:
    require(bool(key), "Specify the failed mandatory check ID")
    root = Path.cwd()
    repository = current_database().processes
    with lock(check_lock(root, run.run_id, key)):
        run = repository.get(root, run.run_id)
        manifest = subject.fresh(run.subject)
        receipt = cycle_runtime.receipts(run).get(key)
        require(
            receipt is not None and receipt["status"] == "FAIL", "Need the current failed check"
        )
        assert receipt is not None
        attempt_id = receipt["attempt_id"]
        if saved := run.state.facts.get("check_failure_origins", {}).get(attempt_id):
            return dict(saved)
        origin = (
            dict(
                check_failure_origin.compare(
                    root,
                    manifest,
                    key,
                    receipt,
                    revision=run.subject["tool_revision"],
                    stopped=stopped,
                )
            )
            if manifest["mode"] == "local"
            else {
                "check_id": key,
                "candidate_attempt_id": attempt_id,
                "baseline_status": "UNAVAILABLE",
                "next_action": "diagnose_failure",
                "reason": "Compare outside this run against the accepted revision; automatic baseline comparison requires a local Review.",
                "settled": True,
            }
        )
        if not origin["settled"]:
            return origin

        def publish(current: ProcessRun, _: engine.Offer) -> dict[str, Any]:
            subject.fresh(current.subject)
            require(cycle_runtime.receipts(current).get(key) == receipt, "Failed check changed")
            cycle_runtime.publish_check_stop(current, manifest, receipt, origin=origin)
            result = {**origin, "report_ref": versioned_report(current)[0]}
            current.state.facts.setdefault("check_failure_origins", {})[attempt_id] = result
            return result

        return engine.change(
            root,
            "code-review",
            run.run_id,
            "internal:review-check-origin:" + attempt_id,
            "diagnose-check",
            {"attempt_id": attempt_id, "check": key},
            publish,
        )


def build_parser(parser: argparse.ArgumentParser | None = None) -> argparse.ArgumentParser:
    parser = parser or argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "action",
        choices=[
            "init",
            "list",
            "status",
            "history",
            "explain",
            "rule-text",
            "diagram",
            "assignment",
            "bind",
            "packet",
            "note",
            "lost",
            "stopped",
            "check",
            "diagnose-check",
            "followup-check",
            "reconcile-check",
            "cancel",
            "submit",
            "finish",
            "decision-packet",
            "prepare-rules",
            "decision-submit",
            "raise-depth",
            "reintake",
            "question",
            "mutation-prepare",
            "mutation-status",
            "mutation-copy",
            "mutation-submit",
            "mutation-record",
            "mutation-execute",
            "mutation-reconcile",
            "clean",
            "report",
            *group_actions.ACTIONS,
        ],
    )
    parser.add_argument("--path", help="Candidate path to explain from a saved Review")
    parser.add_argument("--text-sha256", help="Rule text digest from a published finding")
    parser.add_argument("--workspace", type=Path, help="Workspace for read-only Review inspection")
    parser.add_argument("--run", help="Stable intake name or returned process ID")
    parser.add_argument(
        "--input", type=Path, help="Delivered review subject, report or QA evidence"
    )
    parser.add_argument("--id", help="Direction or registered check ID")
    parser.add_argument("--dispatch", help="Original worker ticket")
    parser.add_argument("--handle", help="Bound worker session handle")
    parser.add_argument(
        "--original-request", help="Reservation being reconciled after confirmed stop"
    )
    parser.add_argument("--evidence", help="Partial observation")
    parser.add_argument("--actor", help="Recorded cancellation author (defaults to coordinator)")
    parser.add_argument("--request", help="Stable mutation ID; reuse after a lost reply")
    parser.add_argument("--version", type=int, help="Read an exact published report version")
    parser.add_argument(
        "--depth", choices=("auto", "low", "medium", "high"), help="Owner's minimum depth at intake"
    )
    parser.add_argument("--attempt", help="Original mutation command attempt ID")
    parser.add_argument(
        "--previous-report",
        type=Path,
        help="JSON reference to the exact report before candidate repair",
    )
    group_actions.add_arguments(parser)
    return parser


def review_mutation(
    current: ProcessRun, manifest: dict[str, Any], args: argparse.Namespace, value: dict[str, Any]
) -> dict[str, Any]:
    if args.action in group_actions.ACTIONS:
        material = CandidateMaterial(current, Path.cwd())
        return group_actions.apply(
            current,
            manifest,
            args,
            value,
            source=material.text,
            targets=material.targets,
            diff=patch_text(manifest),
        )
    if args.action == "decision-submit":
        cycle_runtime.require_green(current, manifest)
        return dict(decisions.record_decisions(current, manifest, value))
    if args.action in {"raise-depth", "reintake"}:
        require(
            not current.state.facts.get("followup_executing"),
            "Reconcile the outstanding Review command before changing its authority",
        )
    if args.action == "raise-depth":
        require(bool(args.depth), "Supply the owner-requested Review depth")
        return dict(decisions.raise_depth(current, args.depth))
    if args.action == "reintake":
        return dict(decisions.record_reintake(current, manifest, value))
    if args.action == "question":
        return cycle_runtime.register_question(current, manifest, value)
    if args.action == "mutation-prepare":
        require(
            cycle_runtime.checks_green(current, manifest)
            and decisions.decision_route(current)["depth"] in {"medium", "high"},
            "Mutation planning requires a green Review at medium or high depth",
        )
        preferred = current.subject.get("preferred_mutation_author")
        if preferred is not None:
            require(
                value.get("author", preferred) == preferred,
                "Mutation author does not match the accepted Implement session",
            )
            value = {**value, "author": preferred}
        return mutations.prepare(current, manifest, value)
    if args.action == "mutation-submit":
        return mutations.submit(current, manifest, value)
    if args.action == "mutation-record":
        require(
            value.get("action") not in {"result", "stopped"},
            "Use the registered mutation executor or reconciliation to observe this result",
        )
        return mutations.record(current, manifest, value)
    return cycle_runtime.worker_action(current, manifest, args, value)


def run_mutation_command(run: ProcessRun, args: argparse.Namespace) -> dict[str, Any]:
    require(args.id and args.attempt, "Supply the original mutation scenario and attempt IDs")
    root = Path.cwd()
    manifest = subject.fresh(run.subject)
    result: dict[str, Any] | None
    if args.action == "mutation-execute":
        result = mutations.execute(run, manifest, root, args.id, args.attempt)
    else:
        result = mutations.reconcile(
            run, manifest, root, args.id, args.attempt, stopped=bool(args.evidence)
        )
    value = (
        {"action": "result", "result": result}
        if result is not None
        else {
            "action": "stopped",
            "scenario_id": args.id,
            "attempt_id": args.attempt,
            "reason": args.evidence,
        }
    )
    require(
        result is not None or bool(args.evidence),
        "The original mutation attempt still has unknown outcome",
    )
    request = "internal:mutation:" + graph_identity([args.attempt, value["action"]])
    return engine.change(
        root,
        "code-review",
        run.run_id,
        request,
        "mutation-result",
        value,
        lambda current, _: mutations.record(current, subject.fresh(current.subject), value),
    )


def explain_path(run: ProcessRun, path: str, side: str) -> dict[str, Any]:
    manifest = run.subject["manifest"]
    rows = [row for row in manifest.get("selection", []) if row[side] == path]
    require(rows, "Path and side are not part of this Review")
    package = run.state.facts.get("rule_package")
    result = []
    for row in rows:
        item = {
            "id": row["id"],
            "kind": row["kind"],
            "role": row["role"],
            "reason": row["reason"],
            "filters": row[side + "_access"],
        }
        if row["role"] != "excluded":
            item["instructions"] = (
                [
                    {**entry, "text": package["texts"][entry["text_sha256"]]}
                    for entry in package["matches"]
                    if (entry["path"], entry["side"]) == (path, side)
                ]
                if package
                else "Instructions have not been selected"
            )
        result.append(item)
    return {
        "snapshot_id": manifest["snapshot_id"],
        "path": path,
        "side": side,
        "operations": result,
    }


def public_history(saved: ProcessRun, events: list[dict[str, Any]]) -> dict[str, Any]:
    subject = dict(saved.subject)
    if (previous := subject.get("previous_review")) and not previous.get("prior_reference_visible"):
        subject["previous_review"] = {
            key: item for key, item in previous.items() if key != "reference"
        }
    state = saved.state.model_dump()
    facts = state["facts"]
    facts.pop("check_reconciliation_transitions", None)
    if "checks" in facts:
        facts["checks"] = receipt_history(facts["checks"])
    for field in ("check_reconciliations", "followup_receipts"):
        if field in facts:
            facts[field] = receipt_map(facts[field])
    if mutation := facts.get(mutations.KEY):
        mutation["attempts"] = {
            key: [mutation_attempt(item) for item in attempts]
            for key, attempts in mutation["attempts"].items()
        }
    return {
        "run_id": saved.run_id,
        "subject": subject,
        "state": state,
        "events": [
            {**event, "result": receipt_metadata(event["result"])}
            if event["event"] in {"check", "reconcile-check", "followup-check"}
            else event
            for event in events
        ],
    }


def read_run(saved: ProcessRun, args: argparse.Namespace) -> dict[str, Any] | None:
    repo = current_database().processes
    if args.action == "explain":
        require(args.path and args.side, "Supply the path and side of the Review operation")
        return explain_path(saved, args.path, args.side)
    if args.action == "rule-text":
        require(args.path and args.side and args.text_sha256, "Supply a saved rule citation")
        require("rules_policy" in saved.subject, "No pinned rule package is available")
        return report_behavior.saved_rule(saved, args.path, args.side, args.text_sha256)
    if args.action == "history":
        return public_history(saved, repo.history(Path.cwd(), saved.run_id))
    if args.action == "diagram":
        graph = engine.program(saved.process, tuple(sorted(saved.definitions.items())))
        return {"run_id": saved.run_id, "mermaid": graph.render(direction="LR")}
    if args.action == "clean":
        require(saved.state.terminal, "Only a completed review can be cleaned")
        return {"run_id": saved.run_id, "history": "retained"}
    if args.action == "report":
        reference, result = versioned_report(saved, args.version)
        return {
            "reference": reference,
            "result": result,
            "markdown": render_report_text(result, reference),
        }
    if args.action == "mutation-status":
        manifest = subject.fresh(saved.subject)
        return {"route": select(saved, "mutation").action, **mutations.status(saved, manifest)}
    if args.action == "mutation-copy":
        return mutations.author_copy(saved, subject.fresh(saved.subject), Path.cwd())
    if args.action == "diagnose-check":
        return diagnose_check(saved, args.id, args.evidence)
    if args.action == "followup-check":
        require(
            args.id and not args.dispatch and not args.handle,
            "Supply the registered Review question ID without a model ticket",
        )
        return followup_checks.execute(Path.cwd(), saved, args.id, args.evidence)
    if args.action in {"mutation-execute", "mutation-reconcile"}:
        return run_mutation_command(saved, args)
    if args.action in {"decision-packet", "group-packet", "packet"}:
        manifest = subject.fresh(saved.subject)
        cycle_runtime.require_green(saved, manifest)
        if args.action == "decision-packet":
            return decisions.decision_packet(saved, manifest)
        if args.action == "group-packet":
            return group_actions.read_packet(saved, args, saved.state.facts["rule_package"])
        worker = engine.active(saved, args.id, args.dispatch)
        require(
            not worker.node.startswith("reviewer-tester:"),
            "Historical Review assignment is read-only",
        )
        require(
            args.handle and worker.handle == args.handle and worker.status == "running",
            "Need the live ticket and its bound handle",
        )
        return cycle_runtime.packet(saved, manifest, worker)
    return None


def before_dispatch(run: ProcessRun, action: str) -> dict[str, Any] | None:
    if action == "prepare-rules":
        return ensure_rule_stage(run)
    if action in {"decision-packet", "decision-submit", "assignment"}:
        prepared = ensure_rule_stage(run)
        if prepared["status"] != "READY":
            return prepared
    return None


def refresh_after_dispatch_preparation(run: ProcessRun, action: str) -> ProcessRun:
    if action in {"decision-packet", "decision-submit", "assignment"}:
        return record(run.run_id)
    return run


def publish_qa(
    current: ProcessRun, manifest: dict[str, Any], value: dict[str, Any]
) -> dict[str, Any]:
    require(select(current, "verification").action == "finish", "Final review gate is unavailable")
    facts = current.state.facts
    require(
        not (facts.get("executing") or facts.get("followup_executing")),
        "Reconcile outstanding checks before QA",
    )
    result, _exit_code = validate_protocol(
        argparse.Namespace(
            manifest=manifest,
            qa_output=value,
            lens_output=[b[-1] for b in facts.get("reports", {}).values()],
            tool_result=[b[-1] for b in facts.get("checks", {}).values()],
            read_source=CandidateMaterial(current, Path.cwd()).text
            if "rules_policy" in current.subject
            else None,
        )
    )
    subject.fresh(current.subject)
    published = cycle_runtime.enrich_result(current, manifest, dict(result))
    if pinned := current.subject.get("rules_policy"):
        if published["pipeline_status"] == "COMPLETE":
            report_behavior.enrich(current, published, value)
        published["rules_policy_id"] = pinned["id"]
        published["completed_stage"] = (
            "reading" if published["pipeline_status"] == "COMPLETE" else "reading_incomplete"
        )
    mutation_report = mutations.status(current, manifest)
    if mutation_report["batch"] is not None:
        published["mutation"] = mutation_report
        if mutation_report["active"] or mutation_report["open"]:
            published = cycle_runtime.incomplete_result(
                published, manifest, "Mutation testing still has an open scenario"
            )
        elif mutation_report["defects"] and published["pipeline_status"] == "COMPLETE":
            if published["code_verdict"] == "APPROVE":
                published["code_verdict"] = "NEEDS_WORK"
            published["next_action"] = "repair_candidate"
            blockers = set(published.get("blocking_finding_ids", []))
            blockers.update(
                mutation_report["scenarios"][key]["scenario"]["finding_id"]
                for key in mutation_report["defects"]
            )
            published["blocking_finding_ids"] = sorted(blockers)
    resolutions = value.get("finding_resolutions", [])
    if previous_work := current.subject.get("previous_review"):
        published = apply_previous_work(
            published, manifest, previous_work, mutation_report, resolutions, current
        )
    else:
        require(not resolutions, "No previous Review findings to resolve")
    facts.setdefault("final", []).append({"qa": value, "result": published})
    if published["pipeline_status"] == "COMPLETE":
        current.state.terminal = "completed"
        current.state.phase = "archived"
    reference = versioned_report(current)[0]
    return {**published, "report_ref": reference}


def _cancel_review(current: ProcessRun, reason: str, actor: str) -> dict[str, Any]:
    require(reason, "Supply a cancellation reason")
    pending = process_work(current)
    require(
        not pending,
        f"Reconcile active checks and stop outstanding workers before cancellation: "
        f"{current.run_id}: {pending}",
    )
    require(bool(actor.strip()), "Cancellation author must be nonblank")
    current.state.terminal = "cancelled"
    current.state.facts["reason"] = reason
    current.state.facts["cancelled_by"] = actor
    return {"terminal": "cancelled", "reason": reason, "cancelled_by": actor}


def require_owner(root: Path, run: ProcessRun, owner: ManagedReviewOwner) -> None:
    require(
        run.run_id == owner.review_id
        and run.process == "code-review"
        and run.subject.get("workspace") == str(root.resolve())
        and run.subject.get("manifest", {}).get("snapshot_id") == owner.snapshot_id
        and run.subject.get("implement_parent", owner.run_id) == owner.run_id,
        f"Review {run.run_id} differs from the owned snapshot of {owner.run_id}",
    )


def saved_status(root: Path, run: ProcessRun, event: str | None) -> dict[str, Any]:
    summary = engine.inspect_status(root, run, event)
    facts = run.state.facts
    summary.update(
        outstanding_checks=facts.get("executing", {}),
        snapshot_id=run.subject.get("manifest", {}).get("snapshot_id"),
        **({"cancelled_by": facts["cancelled_by"]} if "cancelled_by" in facts else {}),
    )
    if not summary["handlers_match"]:
        return summary
    rule_package.pinned_policy(run)
    detail = inspect(run, subject.fresh(run.subject))
    commands = detail["commands"]
    return {**summary, **detail, "command": commands[0] if commands else summary["command"]}


def cancel_managed_review(
    root: Path, owner: ManagedReviewOwner, review_id: str, reason: str
) -> None:
    require(review_id == owner.review_id, "Review does not belong to the parent run")
    repo = current_database().processes

    def apply(current: ProcessRun, _: engine.Offer) -> dict[str, Any]:
        require_owner(root, current, owner)
        return _cancel_review(current, reason, owner.run_id)

    run = repo.get(root, review_id)
    require_owner(root, run, owner)
    if run.state.terminal == "completed":
        return
    if run.state.terminal == "cancelled":
        if run.state.facts.get("cancelled_by") == owner.run_id:
            require(run.state.facts.get("reason") == reason, "Parent cancellation reason changed")
    else:
        engine.change(
            root,
            "code-review",
            review_id,
            graph_identity([owner.key, "cancel"]),
            "cancel",
            [owner.run_id, reason],
            apply,
        )
    mutations.clean_author_copy(repo.get(root, review_id), root)


def operate(args: argparse.Namespace) -> dict[str, Any]:
    workspace = Path.cwd().resolve()
    database = current_database()
    if args.action == "list":
        require(not args.run and not args.dispatch, "List open reviews without a worker or run ID")
        return engine.list_open(workspace, "code-review")
    name = args.run
    require(name, "Select --run")
    if args.action == "status" and not args.dispatch:
        rows = database.inspect_processes(workspace, "code-review", identifier(name))
        require(rows, "Unknown standalone run ID")
        return saved_status(workspace, *rows[0])
    require(not args.actor or args.action == "cancel", "Actor applies only to cancellation")
    if args.dispatch and args.action in {
        "assignment",
        "history",
        "explain",
        "rule-text",
        "report",
        "check",
        "diagnose-check",
        "reconcile-check",
        "cancel",
        "finish",
        "init",
        "clean",
        "diagram",
        "decision-packet",
        "prepare-rules",
        "decision-submit",
        "raise-depth",
        "reintake",
        "question",
        "mutation-prepare",
        "mutation-record",
        "mutation-execute",
        "mutation-reconcile",
    }:
        raise ValueError("The worker ticket permits only its own packet, observations or report")
    if args.action == "status" and args.dispatch:
        args.action = "packet"
    if args.action == "init":
        require(args.input, "Supply the authorized review --input")
        previous = (
            REFERENCE.validate_python(load_object(args.previous_report))
            if args.previous_report
            else None
        )
        return initialize(args.input, name, depth=args.depth, previous_report=previous)
    saved = record(name)
    stage = before_dispatch(saved, args.action)
    if stage is not None:
        return stage
    saved = refresh_after_dispatch_preparation(saved, args.action)
    if (read := read_run(saved, args)) is not None:
        return read
    request = args.request or uuid4().hex
    require(not request.startswith("internal:"), "Reserved internal request namespace")
    if args.action == "check":
        return check(name, args.id, request)
    value = load_object(args.input) if args.input else {}

    recovered = None
    binding_parent: str | None = None

    def apply(current: ProcessRun, _: engine.Offer) -> dict[str, Any]:
        if args.action == "reconcile-check":
            require(recovered is not None, "Original command attempt still has unknown outcome")
            assert recovered is not None
            return reconcile_check(
                current,
                args.id,
                args.original_request,
                recovered,
                request,
                command_identity("reconcile-check", inputs),
            )
        if args.action == "cancel":
            return _cancel_review(current, args.evidence, args.actor or "coordinator")
        manifest = (
            current.subject["manifest"]
            if args.action == "stopped"
            else subject.fresh(current.subject)
        )
        if args.action != "finish":
            result = review_mutation(current, manifest, args, value)
            if args.action == "bind" and binding_parent is not None:
                review_worker_slot(current, args.id, binding_parent, args.dispatch)
            return result
        require(args.input, "Supply QA evidence")
        return publish_qa(current, manifest, value)

    inputs = {
        **group_actions.inputs(args),
        "id": args.id,
        "dispatch": args.dispatch,
        "handle": args.handle,
        "evidence": args.evidence,
        "value": value,
        "original_request": args.original_request,
        "depth": args.depth,
        "actor": args.actor,
    }
    if args.action == "reconcile-check":
        with lock(check_lock(Path.cwd(), saved.run_id, args.id)):
            require(bool(args.original_request), "Specify the original command attempt")
            recovered = command_execution.reconcile(
                Path.cwd(),
                saved.subject["manifest"],
                args.id,
                args.original_request,
                stopped=args.evidence,
                revision=saved.subject["tool_revision"],
            )
            return receipt_metadata(
                engine.change(
                    Path.cwd(), "code-review", saved.run_id, request, args.action, inputs, apply
                )
            )
    if args.action in {"assignment", "bind"}:
        with reservation(workspace), mutation(workspace) as binding_parent:
            if binding_parent is not None:
                _require_managed_parent(saved, binding_parent)
            result = engine.change(
                workspace, "code-review", saved.run_id, request, args.action, inputs, apply
            )
            if args.action == "assignment" and binding_parent is not None:
                # Capacity may be unavailable. Keep the issued ticket durable for its retry.
                with engine.process_lock(workspace, saved.run_id):
                    current = record(saved.run_id)
                    if worker := cycle_runtime.reserved_worker(current, args.id, result):
                        cycle_runtime.require_green(current, current.subject["manifest"])
                        review_worker_slot(current, worker.node, binding_parent, worker.dispatch)
            return result
    result = engine.change(
        workspace, "code-review", saved.run_id, request, args.action, inputs, apply
    )
    if args.action == "cancel" or (
        args.action == "mutation-submit" and value.get("action") in {"patches", "author-stopped"}
    ):
        mutations.clean_author_copy(record(saved.run_id), Path.cwd())
    return result


def run(args: argparse.Namespace) -> int:
    try:
        if (channel := os.environ.get("FACTORY_PILOT_REPORT_SOCKET")) and args.action in {
            "decision-submit",
            "submit",
            "finish",
            "group-read",
        }:
            from factory.runtime.implement_runtime import submit_worker_review

            require(
                args.id and args.dispatch and args.handle, "Protected Review needs its bound ticket"
            )
            reading = args.action == "group-read"
            if reading:
                require(args.group in (None, "main"), "Protected Review only reads main tests")
                value = {
                    key: item
                    for key, item in group_actions.inputs(args).items()
                    if item is not None and key != "group"
                }
            else:
                require(args.input, "Protected Review needs its semantic reply")
                value = load_object(args.input)
            emit_json(
                submit_worker_review(
                    Path(channel),
                    {
                        "review_id": args.run,
                        "node": args.id,
                        "dispatch": args.dispatch,
                        "handle": args.handle,
                        "submission": "submit" if reading else args.action,
                        "value": value,
                    },
                    read_test=reading,
                )
            )
            return 0
        require(
            args.workspace is None
            or args.action in {"report", "list", "status"}
            and not args.dispatch,
            "Workspace override is for read-only Review inspection",
        )
        with chdir(args.workspace) if args.workspace is not None else nullcontext():
            emit_json(operate(args))
    except (
        ValueError,
        OSError,
        KeyError,
        subprocess.CalledProcessError,
        StopIteration,
        TypeError,
    ) as exc:
        if getattr(args, "json", False):
            from factory.cli_output import emit_error

            emit_error("review_run", str(exc))
        else:
            import sys

            print(str(exc) or "Unknown review assignment", file=sys.stderr)
        return 1
    return 0
