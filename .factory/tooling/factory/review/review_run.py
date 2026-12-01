"""Coordinate one current Review protocol on the pinned process graph."""

from __future__ import annotations

import argparse
import re
import subprocess
from contextlib import chdir, nullcontext
from pathlib import Path
from typing import Any
from uuid import uuid4

from factory.cli_output import emit_json
from factory.database.provider import current_database
from factory.dependency_graph import compile_dependencies
from factory.paths import FACTORY_ROOT
from factory.processes import engine
from factory.processes.records import ProcessRun
from factory.review import (
    check_failure_origin,
    command_execution,
    cycle_runtime,
    decisions,
    followup_checks,
    mutations,
    prior_findings,
    subject,
)
from factory.review.protocol.artifact_io import load_object
from factory.review.protocol.diff import load_diff_context
from factory.review.protocol.evidence import validate_tool_results
from factory.review.protocol.lenses import validate_lens
from factory.review.protocol.shapes import LocalSnapshot, ReviewReportRef
from factory.review.render_review_report import render_report_text
from factory.review.report_versions import REFERENCE, read_report, versioned_report
from factory.review.validate_review_protocol import validate_protocol
from factory.runtime.contracts import ReviewMode
from factory.runtime.workflow_config import default_profile, review_mode
from factory.runtime.workflow_core import graph_identity, lock, require


def identifier(name: str | Path) -> str:
    key = str(name)
    return (
        key
        if re.fullmatch(r"code-review-[0-9a-f]{28}", key)
        else engine.identifier("code-review", key)
    )


def record(name: str | Path) -> ProcessRun:
    return current_database().processes.get(Path.cwd(), identifier(name))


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
    previous_report: ReviewReportRef | None = None,
) -> dict[str, Any]:
    root = Path.cwd()
    run_id = identifier(name)
    repo = current_database().processes
    request_hash = graph_identity(
        {"input": raw, "owner_depth": depth, "previous_report": previous_report}
    )
    if repo.exists(root, run_id):
        run = repo.get(root, run_id)
        require(
            run.subject["request_hash"] == request_hash,
            "Review intake already binds a different subject",
        )
        if raw.get("mode") == "local":
            stored = subject.fresh(run.subject)["local_snapshot"]
            require(candidate is None or stored == candidate, "Review intake candidate differs")
    else:
        require(run_id != str(name), "Unknown review ID; use a new intake name")
        intake = {**raw, "review_id": run_id}
        captured = subject.capture(intake, FACTORY_ROOT, candidate=candidate)
        captured["request_hash"] = request_hash
        captured["review_mode"] = mode or review_mode(FACTORY_ROOT / "factory.yaml")
        captured["review_depth"] = depth or "auto"
        captured["mutation_author_requirements"] = {
            "profile": preferred_author["profile"]
            if preferred_author
            else default_profile(FACTORY_ROOT / "factory.yaml", "implementer"),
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
                prior["snapshot_id"] != captured["manifest"]["snapshot_id"],
                "Use follow-up on the same Review for an unchanged snapshot",
            )
            captured["previous_review"] = {
                **prior_review_work(previous_report, prior),
                **prior_findings.prior_reading(
                    repo, root, previous_report, prior, captured["manifest"]
                ),
            }
        run = engine.start(
            root,
            "code-review",
            str(name),
            captured,
            FACTORY_ROOT / "graphs",
            definitions=subject.accepted_graph(FACTORY_ROOT),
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
) -> dict[str, Any]:
    current = mutation["scenarios"]
    required = {
        key: work
        for key, work in previous["mutation_rechecks"].items()
        if key not in current or not mutation_recheck_passed(work["scenario"], current[key])
    }
    open_findings, recorded = prior_findings.resolved_findings(
        manifest, report["check_receipts"], previous, resolutions
    )
    value = {
        **report,
        **prior_findings.blocked_metadata(previous),
        "open_prior_findings": open_findings,
        "finding_resolutions": recorded,
        "required_mutation_rechecks": required,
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


def inspect(run: ProcessRun, manifest: dict[str, Any]) -> dict[str, Any]:
    facts = run.state.facts
    checks = facts.get("checks", {})
    _, counts, errors, _ = validate_tool_results(
        [bucket[-1] for bucket in checks.values()], manifest
    )
    diff, issues = load_diff_context(manifest)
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
            if (
                all(
                    checks.get(dep) and checks[dep][-1]["status"] == "PASS"
                    for dep in check.get("after", [])
                )
                and select(run, "command").action == "check"
            ):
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
            c["id"]: checks[c["id"]][-1]["status"] if c["id"] in checks else "PENDING"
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
    return root / ".factory/memory/review-logs" / run_id / (graph_identity(key) + ".lock")


def check(name: str, key: str, request: str) -> dict[str, Any]:
    root = Path.cwd()
    run_id = identifier(name)
    with lock(check_lock(root, run_id, key)):
        run = current_database().processes.get(root, run_id)
        with command_execution.project_checks(
            root, run.subject["manifest"], key, request
        ) as marker:
            return execute_check(root, run_id, key, request, marker=marker)


def execute_check(
    root: Path, run_id: str, key: str, request: str, *, marker: Path
) -> dict[str, Any]:
    repo = current_database().processes

    def reserve(run: ProcessRun, _: engine.Offer) -> dict[str, Any]:
        manifest = subject.fresh(run.subject)
        require(select(run, "command").action == "check", "Project checks are unavailable")
        commands = {c["id"]: c for c in manifest["checks"]}
        require(key in commands, "Unknown check")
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
        graph = compile_dependencies({k: c.get("after", []) for k, c in commands.items()})
        passed = frozenset(
            k for k, b in facts.get("checks", {}).items() if b[-1]["status"] == "PASS"
        )
        require(key in graph.ready(passed), "Check dependency has no current PASS")
        active[key] = {"request": request, "attempt": len(previous) + 1}
        return dict(active[key])

    inputs = {"check": key}
    # Claim once before side effects. A second caller must observe an unknown owner until the receipt commits.
    owner = uuid4().hex

    def claim_command(run: ProcessRun, selected: engine.Offer) -> dict[str, Any]:
        reserved = reserve(run, selected)
        reserved["owner"] = owner
        return reserved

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
    run: ProcessRun, key: str, original: str | None, recovered: dict[str, Any]
) -> dict[str, Any]:
    facts = run.state.facts
    pending = facts.get("executing", {}).get(key)
    require(pending and original == pending["request"], "Identify the original command execution")
    del facts["executing"][key]
    facts.setdefault("checks", {}).setdefault(key, []).append(recovered)
    facts.setdefault("check_reconciliations", {})[original] = recovered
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
            "status",
            "history",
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
        ],
    )
    parser.add_argument("--workspace", type=Path, help="Workspace for opening a published report")
    parser.add_argument("--run", required=True, help="Stable intake name or returned process ID")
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
    return parser


def review_mutation(
    current: ProcessRun, manifest: dict[str, Any], args: argparse.Namespace, value: dict[str, Any]
) -> dict[str, Any]:
    if args.action == "decision-submit":
        require(
            cycle_runtime.checks_green(current, manifest),
            "Mandatory command receipts must pass before Decision submission",
        )
        return dict(decisions.record_decisions(current, manifest, value))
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


def read_run(saved: ProcessRun, args: argparse.Namespace) -> dict[str, Any] | None:
    repo = current_database().processes
    if args.action == "history":
        return {
            "run_id": saved.run_id,
            "subject": saved.subject,
            "state": saved.state.model_dump(),
            "events": repo.history(Path.cwd(), saved.run_id),
        }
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
        require(args.dispatch and args.handle, "Need the bound Tester ticket and handle")
        return followup_checks.execute(
            Path.cwd(), saved, args.id, args.dispatch, args.handle, args.evidence
        )
    if args.action in {"mutation-execute", "mutation-reconcile"}:
        return run_mutation_command(saved, args)
    if args.action == "status":
        return {"run_id": saved.run_id, **inspect(saved, subject.fresh(saved.subject))}
    if args.action == "decision-packet":
        manifest = subject.fresh(saved.subject)
        require(
            cycle_runtime.checks_green(saved, manifest),
            "Mandatory command receipts must pass before Decision intake",
        )
        return decisions.decision_packet(saved, manifest)
    if args.action == "packet":
        worker = engine.active(saved, args.id, args.dispatch)
        require(
            args.handle and worker.handle == args.handle and worker.status == "running",
            "Need the live ticket and its bound handle",
        )
        manifest = subject.fresh(saved.subject)
        return cycle_runtime.packet(saved, manifest, worker)
    return None


def operate(args: argparse.Namespace) -> dict[str, Any]:
    name = args.run
    require(not args.actor or args.action == "cancel", "Actor applies only to cancellation")
    if args.dispatch and args.action in {
        "assignment",
        "history",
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
    if (read := read_run(saved, args)) is not None:
        return read
    request = args.request or uuid4().hex
    require(not request.startswith("internal:"), "Reserved internal request namespace")
    if args.action == "check":
        return check(name, args.id, request)
    value = load_object(args.input) if args.input else {}

    recovered = None

    def apply(current: ProcessRun, _: engine.Offer) -> dict[str, Any]:
        if args.action == "reconcile-check":
            require(recovered is not None, "Original command attempt still has unknown outcome")
            assert recovered is not None
            return reconcile_check(current, args.id, args.original_request, recovered)
        if args.action == "cancel":
            require(
                args.evidence
                and not current.state.facts.get("executing")
                and not current.state.facts.get("followup_executing")
                and not mutations.has_unsettled_execution(current)
                and not any(
                    a.status in {"reserved", "running", "unknown"}
                    for group in current.state.attempts.values()
                    for a in group
                ),
                "Reconcile active checks and stop outstanding workers before cancellation",
            )
            current.state.terminal = "cancelled"
            actor = args.actor or "coordinator"
            require(bool(actor.strip()), "Cancellation author must be nonblank")
            current.state.facts["reason"] = args.evidence
            current.state.facts["cancelled_by"] = actor
            return {"terminal": "cancelled", "reason": args.evidence, "cancelled_by": actor}
        manifest = (
            current.subject["manifest"]
            if args.action == "stopped"
            else subject.fresh(current.subject)
        )
        if args.action != "finish":
            return review_mutation(current, manifest, args, value)
        require(
            select(current, "verification").action == "finish", "Final review gate is unavailable"
        )
        require(args.input, "Supply QA evidence")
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
            )
        )
        subject.fresh(current.subject)
        published = cycle_runtime.enrich_result(current, manifest, dict(result))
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
                published, manifest, previous_work, mutation_report, resolutions
            )
        else:
            require(not resolutions, "No previous Review findings to resolve")
        facts.setdefault("final", []).append({"qa": value, "result": published})
        if published["pipeline_status"] == "COMPLETE":
            current.state.terminal = "completed"
            current.state.phase = "archived"
        reference = versioned_report(current)[0]
        return {**published, "report_ref": reference}

    inputs = {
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
            return engine.change(
                Path.cwd(), "code-review", saved.run_id, request, args.action, inputs, apply
            )
    result = engine.change(
        Path.cwd(), "code-review", saved.run_id, request, args.action, inputs, apply
    )
    if args.action == "cancel" or (
        args.action == "mutation-submit" and value.get("action") in {"patches", "author-stopped"}
    ):
        mutations.clean_author_copy(record(saved.run_id), Path.cwd())
    return result


def run(args: argparse.Namespace) -> int:
    try:
        require(
            args.workspace is None or args.action == "report",
            "Workspace override is for reading a report",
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
