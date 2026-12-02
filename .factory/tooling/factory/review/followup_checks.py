"""Execute one registered check for a bound Tester question."""

from pathlib import Path
from typing import Any
from uuid import uuid4

from factory.database.provider import current_database
from factory.processes import engine
from factory.processes.records import ProcessRun
from factory.review import command_execution, subject
from factory.review.command_plan import command_inputs
from factory.review.receipt_view import receipt_metadata
from factory.runtime.workflow_core import graph_identity, lock, relative, require


def request_key(run_id: str, node: str) -> str:
    return "followup:" + graph_identity([run_id, node])


def execute(
    root: Path,
    run: ProcessRun,
    node: str,
    dispatch: str,
    handle: str,
    stopped: str | None,
) -> dict[str, Any]:
    repository = current_database().processes
    namespace = request_key(run.run_id, node)
    guard = relative(
        root, ".factory/memory/review-logs/" + run.run_id + "/" + namespace[9:] + ".lock"
    )
    with lock(guard, wait=True):
        run = repository.get(root, run.run_id)
        manifest, question, check = assigned_check(run, node, dispatch, handle)
        question_id = question["id"]
        if receipt := run.state.facts.get("followup_receipts", {}).get(question_id):
            validated = command_execution.validate_receipt(manifest, check, namespace, receipt)
            return receipt_metadata(validated)
        worker = engine.active(run, node, dispatch)
        pending = run.state.facts.get("followup_executing", {}).get(question_id)
        if pending is not None:
            require(
                pending["dispatch"] == dispatch and worker.status in {"running", "unknown"},
                "Recover through the original Tester command ticket",
            )
            value = command_execution.reconcile(
                root,
                manifest,
                check,
                namespace,
                stopped=stopped,
                revision=run.subject["tool_revision"],
            )
            require(
                value is not None,
                "Original Tester command outcome unknown; reconcile after confirmed stop",
            )
            assert value is not None
        else:
            require(worker.status == "running", "Need the live Tester ticket")
            require(not stopped, "Only a reserved Tester check can be reconciled")
            require(
                all(relative(root, path).is_file() for path in command_inputs(manifest, check)),
                "A registered Tester command input is unavailable",
            )
            with command_execution.project_checks(root, manifest, check, namespace) as marker:
                owner = uuid4().hex

                def reserve(current: ProcessRun, _: engine.Offer) -> dict[str, Any]:
                    assigned_check(current, node, dispatch, handle)
                    record = {"owner": owner, "dispatch": dispatch, "check": check}
                    pending = current.state.facts.setdefault("followup_executing", {})
                    return dict(pending.setdefault(question_id, record))

                reserved = engine.change(
                    root,
                    "code-review",
                    run.run_id,
                    "internal:" + namespace,
                    "reserve-followup",
                    {"node": node, "check": check},
                    reserve,
                )
                require(reserved["owner"] == owner, "Original Tester command is already reserved")
                value = command_execution.run_check(
                    root,
                    manifest,
                    check,
                    namespace,
                    marker=marker,
                    revision=run.subject["tool_revision"],
                )

        def publish(current: ProcessRun, _: engine.Offer) -> dict[str, Any]:
            assigned_check(current, node, dispatch, handle)
            del current.state.facts["followup_executing"][question_id]
            current.state.facts.setdefault("followup_receipts", {})[question_id] = value
            return value

        result = engine.change(
            root,
            "code-review",
            run.run_id,
            "internal:" + namespace + ":result",
            "followup-check",
            {"node": node, "check": check},
            publish,
        )
        return receipt_metadata(result)


def assigned_check(
    run: ProcessRun, node: str, dispatch: str, handle: str
) -> tuple[dict[str, Any], dict[str, Any], str]:
    require(node.startswith("reviewer-tester:"), "Need the assigned Tester ticket")
    worker = engine.active(run, node, dispatch)
    require(bool(handle) and worker.handle == handle, "Use the original Tester session binding")
    key = node.removeprefix("reviewer-tester:")
    question = run.state.facts.get("cycle_questions", {}).get(key)
    require(question is not None, "Unknown Tester question")
    manifest = subject.fresh(run.subject)
    value = question["question"]
    check = value.get("test_subject", {}).get("followup_check_id")
    require(
        check is not None
        and any(declared["id"] == check for declared in manifest.get("followup_checks", [])),
        "No applicable registered command for this Tester question",
    )
    return manifest, value, check
