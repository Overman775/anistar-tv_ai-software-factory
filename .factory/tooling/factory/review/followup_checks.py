"""Run a registered command authorized by a current Review evidence question."""

from collections.abc import Mapping
from contextlib import nullcontext
from pathlib import Path
from typing import Any
from uuid import uuid4

from factory.database.provider import current_database
from factory.database.sqlite.adapter import storage_lock
from factory.isolated_runs.binding import mutation
from factory.processes import engine
from factory.processes.records import ProcessRun
from factory.review import command_execution, subject
from factory.review.command_plan import registered_check, resolve_command
from factory.review.receipt_view import receipt_metadata
from factory.runtime.workflow_core import graph_identity, relative, require


class FollowupOutcomeUnknown(ValueError):
    """The original authorized command must be reconciled before further Review work."""


def bound_request(
    run: ProcessRun, manifest: dict[str, Any], question: Mapping[str, Any]
) -> tuple[dict[str, Any], str, str]:
    saved = run.state.facts["cycle_questions"][question["id"]]
    test = question["test_subject"]
    check = test["followup_check_id"]
    binding = graph_identity(
        [run.run_id, manifest["snapshot_id"], saved["main_dispatch"], question, check]
    )
    return {**manifest, "followup_test": {check: test["test"]}}, check, "followup:" + binding


def _authorized(run: ProcessRun, question_id: str) -> tuple[dict[str, Any], str, str]:
    from factory.review import cycle_runtime, reviewer_jobs

    saved = run.state.facts.get("cycle_questions", {}).get(question_id)
    current_receipt = question_id in run.state.facts.get("followup_receipts", {})
    require(
        saved is not None and (not run.state.terminal or current_receipt),
        "Need an open registered Review question",
    )
    main = cycle_runtime.current_main(run)
    require(
        main is not None and saved.get("main_dispatch") == main.dispatch,
        "Review question is not bound to the current accepted main Review attempt",
    )
    manifest = subject.fresh(run.subject)
    require(cycle_runtime.checks_green(run, manifest), "Review prerequisites changed")
    question = reviewer_jobs.validate_question(run, manifest, saved["question"])
    test = question.get("test_subject", {})
    require(test.get("followup_check_id"), "No applicable command for this Review question")
    bound, check, namespace = bound_request(run, manifest, question)
    command_execution.require_check_capabilities(bound, check)
    command_execution.require_followup_selector(registered_check(bound, check), test["test"])
    if question_id not in run.state.facts.get("followup_receipts", {}):
        plan = reviewer_jobs.plan_question(run, manifest, question, saved["assessment"])
        require(plan["action"] == "registered-check", "Review question did not authorize execution")
    return bound, check, namespace


def execute(
    root: Path,
    run: ProcessRun,
    question_id: str,
    stopped: str | None,
    *,
    managed: bool = False,
    reconcile_only: bool = False,
    stopping: bool = False,
) -> dict[str, Any]:
    require(not stopping or reconcile_only, "Review stop cannot authorize a new follow-up check")
    require(
        not reconcile_only or stopped is None, "Recovery needs recorded Review command evidence"
    )
    repository = current_database().processes
    guard = f".factory/memory/review-logs/{run.run_id}/{graph_identity(question_id)}.lock"
    with storage_lock(root, guard, wait=not reconcile_only):
        run = repository.get(root, run.run_id)
        manifest, check, namespace = _authorized(run, question_id)
        revision = run.subject["tool_revision"]
        if receipt := run.state.facts.get("followup_receipts", {}).get(question_id):
            return receipt_metadata(
                command_execution.validate_current_receipt(
                    root, manifest, check, namespace, revision, receipt
                )
            )
        pending = run.state.facts.get("followup_executing", {}).get(question_id)
        if pending is not None:
            require(
                (pending.get("request"), pending.get("check")) == (namespace, check),
                "Original Review reservation changed",
            )
            value = command_execution.reconcile(
                root,
                manifest,
                check,
                namespace,
                stopped=stopped,
                revision=revision,
                abandon_unstarted=stopping,
            )
            if value is None:
                raise FollowupOutcomeUnknown(
                    "Original command outcome unknown; confirm stop to reconcile"
                )
            if reconcile_only:
                value = command_execution.validate_current_receipt(
                    root, manifest, check, namespace, revision, value
                )
        else:
            if reconcile_only:
                raise FollowupOutcomeUnknown("No original Review follow-up reservation")
            require(not stopped, "Only a reserved Review check can be reconciled")
            require(
                all(
                    relative(root, path).is_file()
                    for path in resolve_command(manifest, check).inputs
                ),
                "A registered Review command input is unavailable",
            )
            with command_execution.project_checks(root, manifest, check, namespace) as marker:
                owner = uuid4().hex

                def reserve(current: ProcessRun, _: engine.Offer) -> dict[str, Any]:
                    require(
                        _authorized(current, question_id) == (manifest, check, namespace),
                        "Review command authorization changed",
                    )
                    record = {"owner": owner, "request": namespace, "check": check}
                    pending = current.state.facts.setdefault("followup_executing", {})
                    return dict(pending.setdefault(question_id, record))

                with mutation(root) if managed else nullcontext():
                    reserved = engine.change(
                        root,
                        "code-review",
                        run.run_id,
                        "internal:" + namespace,
                        "reserve-followup",
                        {"question": question_id, "check": check},
                        reserve,
                    )
                require(reserved["owner"] == owner, "Original Review command is already reserved")
                value = command_execution.run_check(
                    root, manifest, check, namespace, marker=marker, revision=revision
                )

        assert value is not None

        def publish(current: ProcessRun, _: engine.Offer) -> dict[str, Any]:
            require(
                _authorized(current, question_id) == (manifest, check, namespace),
                "Review command authorization changed",
            )
            del current.state.facts["followup_executing"][question_id]
            current.state.facts.setdefault("followup_receipts", {})[question_id] = value
            return value

        with mutation(root) if reconcile_only and not stopping else nullcontext():
            result = engine.change(
                root,
                "code-review",
                run.run_id,
                "internal:" + namespace + ":result",
                "followup-check",
                {"question": question_id, "check": check},
                publish,
            )
        return receipt_metadata(result)
