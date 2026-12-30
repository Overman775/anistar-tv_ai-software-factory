"""Coordinator entry point for the manual self-improvement graph."""

import argparse
import json
from pathlib import Path
from typing import Any, Final

from factory.cli_output import emit_error, emit_json
from factory.database.provider import current_database
from factory.graphs.program import Operations
from factory.processes import (
    engine,
    improvement_evidence,
    improvement_intake,
    improvement_usage,
    retro_run,
    retro_sources,
)
from factory.processes.cli import control
from factory.processes.configuration import load_process_config
from factory.processes.records import ProcessRun
from factory.runtime.retro.models import RetroReport
from factory.runtime.workflow_core import graph_identity, require

PROCESS: Final = "self-improvement"


def operations() -> Operations:
    return engine.register(
        ("intake", "retro", "selection", "implementation", "delivery", "finished"),
        "improvement_phase",
        {
            "prepare_review": engine.offer("prepare"),
            "review_sources": engine.offer("retro", "retro"),
            "select_finding": engine.offer("judge", "judge"),
            "advance_implement": engine.offer("child"),
            "deliver_result": engine.offer("delivery"),
            "return_report": engine.offer("finish"),
        },
    )


def build_parser(parser: argparse.ArgumentParser) -> argparse.ArgumentParser:
    parser.add_argument(
        "action",
        choices=[
            "init",
            "status",
            "history",
            "claim",
            "bind",
            "packet",
            "lost",
            "not-sent",
            "stopped",
            "preselect",
            "report",
            "child",
            "delivery",
            "cancel",
            "pause",
            "resume",
            "lesson-reply",
            "pr-status",
            "evidence",
        ],
        help="Start or resume the selected manual cycle, or reconcile a worker ticket",
    )
    parser.add_argument(
        "--workspace", type=Path, default=Path.cwd(), help="Permanent coordinator checkout"
    )
    parser.add_argument(
        "--config",
        type=Path,
        help="Factory configuration to pin at intake",
    )
    parser.add_argument("--variant", help="Registry variant, defaults to configured project")
    parser.add_argument(
        "--source-workspace", type=Path, help="Checkout containing the source evidence"
    )
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--source-run", help="Review just this workflow run")
    group.add_argument(
        "--source-file", help="Review just this file relative to the source checkout"
    )
    group.add_argument(
        "--report-run", help="Use this completed standalone Retro process and its frozen evidence"
    )
    group.add_argument("--finding", help="Ask Judge to reconsider exactly this existing finding")
    parser.add_argument(
        "--analysis-only",
        action="store_true",
        help="Return only a report; preserve the general cursor",
    )
    parser.add_argument("--source-process", default="session", help="Process of the supplied file")
    parser.add_argument(
        "--task", default="Review this factory's evidence", help="Owner's question and scope"
    )
    parser.add_argument(
        "--repository", type=Path, help="Checkout in which the improvement may be tested"
    )
    parser.add_argument(
        "--allow-path",
        action="append",
        default=[],
        help="Authorized repository-relative write scope (repeatable)",
    )
    parser.add_argument(
        "--allow-pr",
        action="store_true",
        help="Owner authorizes publication of the verified change",
    )
    parser.add_argument(
        "--allow-capture",
        action="store_true",
        help="Owner authorizes delegated Capture of a selected lesson",
    )
    parser.add_argument("--base", help="Commit hash of the approved comparison base")
    parser.add_argument("--target-branch", help="Approved delivery branch")
    parser.add_argument(
        "--usage-file",
        type=Path,
        help="Optional JSON list of provider measurements for the bound worker report",
    )
    parser.add_argument("--run", help="Self-improvement process ID")
    parser.add_argument("--request", help="Stable ID for each transition, including claim and bind")
    parser.add_argument("--dispatch", help="Issued role ticket")
    parser.add_argument("--handle", help="Bind the observed session before requesting its packet")
    parser.add_argument(
        "--evidence", help="Observed transport result, pause, or cancellation reason"
    )
    parser.add_argument(
        "--report",
        type=Path,
        help="UTF-8 RetroReport JSON from the bound worker. See output_schema in the Retro packet.",
    )
    parser.add_argument(
        "--payload", type=Path, help="Structured Judge, child, or delivery operation JSON"
    )
    parser.add_argument(
        "--reviewed-run",
        action="append",
        help="Run actually covered in the returned general Retro report (repeatable)",
    )
    parser.add_argument("--key", help="Stable owner-question key")
    parser.add_argument(
        "--answer",
        choices=["allow", "decline"],
        help="Owner's decision on the specified lesson question",
    )
    return parser


def _status(root: Path, run: ProcessRun) -> dict[str, Any]:
    from factory.processes.improvement_selection import capture_results

    result = engine.status(run)
    if captures := capture_results(root, run):
        result["teacher_results"] = captures
    result["usage"] = improvement_usage.report(run)
    result.update(
        questions=run.subject["questions"],
        gaps=run.subject["gaps"],
        queue_size=run.subject["queue_size"],
        selected=run.subject["selected"],
        sample=run.subject["sample"],
        unavailable_sources=[
            {"run_id": r, "reference": ref, "reason": cause}
            for r, missing in run.subject["source_gaps"].items()
            for ref, cause in missing.items()
        ],
        **run.state.facts,
    )
    from factory.processes import improvement_delivery

    if "delivery" in run.state.facts:
        result["delivery"] = improvement_delivery.recorded_delivery(root, run)
    if run.subject["intake"]["scope"] == "general":
        try:
            result["closed_prs"] = improvement_delivery.closed_prs(
                root,
                run.subject["variant"],
                run.subject["intake"]["source"],
                run.subject["project"],
            )
        except improvement_intake.ERRORS as exc:
            result["gaps"] = result["gaps"] | {"closed-prs": str(exc)}
        current = improvement_intake.reminders(root, run)
        result["questions"] = list(
            {(q.run_id, q.key): q.model_dump() for q in current.questions}.values()
        )
        result["gaps"] = result["gaps"] | current.gaps
    elif "selection" in result:
        from factory.processes.improvement_selection import ballot_with_questions

        result["questions"] = ballot_with_questions(
            root, run.subject["variant"], run.run_id, result["selection"]
        )["questions"]
    if result["dispatch"] and result["dispatch"]["status"] == "unknown":
        result["transport"] = "status-unknown"
    return result


def _finish(run: ProcessRun, outcome: str) -> None:
    run.state.phase = "finished"
    run.state.terminal = "completed"
    run.state.facts["outcome"] = outcome


def _accept(
    root: Path,
    run: ProcessRun,
    report: RetroReport,
    *,
    imported: bool,
    reviewed: list[str] | None = None,
) -> dict[str, Any]:
    db = current_database()
    assigned = retro_run.assignment(run, report.dispatch)
    assigned.validate_report(report, imported=imported)
    subject = run.subject
    covered = set(reviewed or [])
    if subject["intake"]["scope"] == "general":
        require(
            reviewed is not None
            and covered.issubset(subject["selected"])
            and {o.source_id for o in report.observations}.issubset(covered),
            "Name each reviewed run from the frozen sample and cover every reported episode",
        )
    receipt = None
    if assigned.mode == "record":
        receipt = (
            db.retro.import_report(root, assigned, report)
            if imported
            else db.retro.submit(root, assigned.dispatch, report, variant=assigned.variant)
        )
    ids = list(subject["ready"])
    if receipt:
        from factory.processes import improvement_selection

        ids.extend(
            improvement_selection.eligible(
                root, assigned.variant, [r.finding_id for r in receipt.observations]
            )
        )
    facts = run.state.facts
    facts.update(
        report=report.model_dump(mode="json"),
        receipt=receipt.model_dump(mode="json") if receipt else None,
        finding_ids=list(dict.fromkeys(ids)),
        reviewed=sorted(covered),
        remaining=max(0, subject["queue_size"] - len(covered.difference(subject["source_gaps"]))),
        accepted=[ref for r in sorted(covered) for ref in subject["references"].get(r, [])]
        if assigned.mode == "record"
        else [],
    )
    if assigned.mode == "analysis-only" or not facts["finding_ids"]:
        _finish(run, "incomplete" if subject["gaps"] else "reported")
    else:
        run.state.phase = "selection"
    return facts


def _prepare(root: Path, record: ProcessRun, _: engine.Offer) -> dict[str, Any]:
    s = record.subject
    record.state.facts.update(reviewed=[], remaining=s["queue_size"])
    if incoming := s["incoming_report"]:
        return _accept(
            root, record, RetroReport.model_validate_json(json.dumps(incoming)), imported=True
        )
    if s["sources"]:
        record.state.phase = "retro"
    elif s["ready"] and s["mode"] == "record":
        record.state.facts["finding_ids"] = s["ready"]
        record.state.phase = "selection"
    else:
        _finish(record, "incomplete" if s["gaps"] else "no-new-events")
    return {"phase": record.state.phase}


def _packet(root: Path, record: ProcessRun, node: str, dispatch: str) -> dict[str, Any]:
    subject = record.subject
    shared = {
        "run_id": record.run_id,
        "dispatch": dispatch,
        "registry_workspace": str(root),
        "profile": subject["profiles"][node],
        "variant": subject["variant"],
        "context": subject["packets"][node],
        "mode": subject["mode"],
    }
    intake = subject["intake"]
    sources = [
        retro_sources.SourceMaterial.model_validate_json(json.dumps(m)) for m in subject["sources"]
    ]
    if node == "judge":
        from factory.processes import improvement_selection

        return (
            shared
            | improvement_selection.packet(root, record, dispatch)
            | {
                "sources": [retro_sources.worker_material(m) for m in sources],
                "source_workspace": intake["source"],
            }
        )
    if intake["file"] and sources:
        fresh = retro_sources.supplied_material(
            Path(intake["source"]), intake["file"], intake["source_process"], registry=root
        )
        require(fresh.facts == sources[0].facts, "Supplied source changed since intake")
    return (
        shared
        | {
            "sources": [retro_sources.worker_material(m) for m in sources],
            "source_workspace": intake["source"],
            "weekly": subject["weekly"],
            "gaps": subject["gaps"],
        }
        | retro_sources.report_contract(PROCESS, general=intake["scope"] == "general")
    )


def _initialize(root: Path, args: argparse.Namespace) -> dict[str, Any]:
    run = improvement_intake.init(root, args)
    if run.state.phase == "intake":
        engine.change(
            root,
            PROCESS,
            run.run_id,
            "intake-preparation",
            "prepare",
            {},
            lambda r, s: _prepare(root, r, s),
        )
    return _status(root, current_database().processes.get(root, run.run_id))


def _control(
    root: Path, record: ProcessRun, selected: engine.Offer, action: str, data: dict[str, Any]
) -> dict[str, Any]:
    if action == "bind" and selected.role == "judge":
        require(
            data["handle"]
            not in {
                a.handle
                for a in record.state.attempts.get("judge", [])
                if a.dispatch != data["dispatch"]
            },
            "A replacement Judge needs a fresh session",
        )
        retro_handles = {a.handle for a in record.state.attempts.get("retro", [])}
        require(
            data["handle"] not in retro_handles
            and data["handle"] not in record.subject["source_authors"],
            "Judge must use a session independent of Retro",
        )
    result = control(root, record, selected, action, data)
    # Cancellation bypasses graph resolution, including after handler drift.
    if action == "cancel" and record.state.phase == "implementation":
        from factory.processes import improvement_child

        improvement_child.cancel_reservation(root, record, data["evidence"])
    if action in {"claim", "not-sent"} and selected.role:
        packet = record.subject["packets"][selected.role]
        result.update(
            profile=record.subject["profiles"][selected.role],
            model=packet["model"],
            adapter=packet["profile"]["adapter"],
        )
    if action == "bind" and selected.action == "retro":
        current_database().retro.register_assignment(
            root, retro_run.assignment(record, result["dispatch"])
        )
    if action == "stopped" and result["role"] == "retro":
        current_database().retro.revoke_assignment(root, result["dispatch"])
    return result


def operate(args: argparse.Namespace) -> dict[str, Any]:
    root = args.workspace.resolve()
    require(root.is_dir(), "Controller checkout unavailable")
    db = current_database()
    if args.action == "evidence":
        require(
            args.request and args.payload, "Supply stable request ID and referenced evidence JSON"
        )
        project = load_process_config(root, args.config)["_project"]["data"]["id"]
        source = (args.source_workspace or root).resolve()
        scope = improvement_evidence.scope_key(source, project, args.variant or project)
        ref = improvement_evidence.receive(
            db, source, scope, args.request, json.loads(args.payload.read_bytes())
        )
        return {"evidence": ref}
    if args.action == "init":
        return _initialize(root, args)
    if args.action == "lesson-reply":
        from factory.processes import improvement_selection

        require(
            args.variant and args.finding and args.key and args.answer,
            "Supply variant, finding, question key and owner answer",
        )
        return improvement_selection.reply_lesson(
            root, args.variant, args.finding, args.key, args.answer == "allow"
        )
    require(args.run, "Select a self-improvement run")
    run = db.processes.get(root, args.run)
    require(run.process == PROCESS, "Run belongs to another process")
    if args.action == "pr-status":
        from factory.processes.improvement_delivery import reconcile_pr

        return reconcile_pr(root, run)
    if args.action == "status":
        return _status(root, run)
    if args.action == "history":
        return {"run_id": args.run, "history": db.processes.history(root, args.run)}
    node = engine.resolve(run).action
    if args.action == "packet":
        attempt = engine.active(run, node, args.dispatch)
        require(
            attempt.status == "running"
            and attempt.handle == args.handle
            and args.handle
            and not run.state.terminal
            and not run.state.paused
            and engine.handlers() == run.handlers,
            "Need a bound active ticket, pinned handlers and matching handle",
        )
        return _packet(root, run, node, attempt.dispatch)
    require(args.request, "Provide a stable transition request")
    report = RetroReport.model_validate_json(args.report.read_bytes()) if args.report else None
    payload = json.loads(args.payload.read_bytes()) if args.payload else {}
    require(isinstance(payload, dict), "Payload must be a JSON object")
    data = {
        "dispatch": args.dispatch,
        "handle": args.handle,
        "evidence": args.evidence,
        "report": graph_identity(report.model_dump(mode="json")) if report else None,
        "payload": graph_identity(payload),
        "reviewed": args.reviewed_run,
    }

    if (
        args.action == "delivery"
        and run.state.terminal == "completed"
        and run.state.facts.get("delivery", {}).get("method") == "pr"
        and payload == {"action": "publish"}
    ):
        from factory.processes import improvement_delivery

        # A repeated command can also arrive under a new request ID after PR closure.
        db.processes.receipt(root, run.run_id, args.request, graph_identity([args.action, data]))
        return improvement_delivery.recorded_delivery(root, run)

    usage, usage_identity = improvement_usage.read(args.usage_file, args.action)
    data.update(usage_identity)

    def apply(record: ProcessRun, selected: engine.Offer) -> dict[str, Any]:
        action = args.action
        if action in {"preselect", "report"}:
            attempt = engine.active(record, selected.action, args.dispatch)
            require(
                attempt.status == "running" and attempt.handle == args.handle and args.handle,
                "Need the bound running worker and its matching handle",
            )
            runner = record.subject.get("runners", {}).get(attempt.role, "native")
            improvement_usage.receive(attempt, usage, record, runner=runner)
            if selected.action == "judge":
                from factory.processes import improvement_selection

                if action == "preselect":
                    return improvement_selection.preselect(root, record, attempt.dispatch, payload)
                result = improvement_selection.complete(root, record, attempt.dispatch, payload)
            else:
                require(
                    selected.action == "retro"
                    and action == "report"
                    and report
                    and report.dispatch == attempt.dispatch,
                    "Return the Retro report for the bound ticket",
                )
                assert report is not None
                result = _accept(root, record, report, imported=False, reviewed=args.reviewed_run)
            attempt.status, attempt.outcome = "done", "reported"
            return result
        if action in {"child", "delivery"}:
            require(selected.action == action, "Requested operation is outside current graph phase")
            if action == "child":
                from factory.processes import improvement_child

                return improvement_child.advance(root, record, payload)
            from factory.processes import improvement_delivery

            return improvement_delivery.advance(root, record, payload)
        return _control(root, record, selected, action, data)

    outcome = engine.change(
        root, PROCESS, args.run, args.request, args.action, data, apply, reconcile_dispatch=True
    )
    from factory.processes.improvement_selection import ballot_with_questions

    return ballot_with_questions(root, run.subject["variant"], run.run_id, outcome)


def execute(args: argparse.Namespace) -> int:
    try:
        emit_json(operate(args))
        return 0
    except (ValueError, OSError, LookupError) as exc:
        emit_error("self_improvement", str(exc))
        return 1
