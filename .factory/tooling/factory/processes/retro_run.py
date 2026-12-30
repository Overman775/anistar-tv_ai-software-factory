"""Issue and recover the same Retro role for a standalone retrospective."""

import argparse
import json
from pathlib import Path
from typing import Any

from factory.cli_output import emit_error, emit_json
from factory.context import context
from factory.database.provider import current_database
from factory.graphs.program import Operations
from factory.processes import engine, improvement_usage
from factory.processes.cli import control
from factory.processes.configuration import load_process_config, process_config
from factory.processes.records import ProcessRun
from factory.processes.retro_sources import (
    SourceMaterial,
    report_contract,
    supplied_material,
    worker_material,
    workflow_material,
)
from factory.runtime.retro.models import RetroAssignment, RetroReport
from factory.runtime.workflow_config import improvement_profile
from factory.runtime.workflow_core import Invalid, graph_identity, require


def operations() -> Operations:
    return engine.register((), "retro_outcome", {"review_sources": engine.offer("retro", "retro")})


def build_parser(parser: argparse.ArgumentParser) -> argparse.ArgumentParser:
    parser.add_argument(
        "action",
        choices=[
            "init",
            "claim",
            "bind",
            "lost",
            "not-sent",
            "stopped",
            "cancel",
            "packet",
            "report",
            "status",
            "history",
        ],
    )
    parser.add_argument(
        "--workspace", type=Path, default=Path.cwd(), help="Permanent controller checkout"
    )
    parser.add_argument(
        "--config",
        type=Path,
        help="Selected factory configuration",
    )
    parser.add_argument(
        "--source-workspace", type=Path, help="Checkout containing the authorized source"
    )
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--source-run", help="Inspect only this workflow run")
    group.add_argument("--source-file", help="Inspect only this supplied file or saved session")
    parser.add_argument(
        "--source-process", default="session", help="Process named by the owner for this file"
    )
    parser.add_argument(
        "--task", default="Review the selected evidence", help="Owner's question and limits"
    )
    parser.add_argument(
        "--analysis-only", action="store_true", help="Return the report without registry writes"
    )
    parser.add_argument("--variant", help="Registry scope; defaults to the selected project ID")
    parser.add_argument("--run", help="Retrospective process ID")
    parser.add_argument("--request", help="Stable request ID for this operation")
    parser.add_argument("--dispatch", help="Issued Retro ticket")
    parser.add_argument("--handle", help="Observed worker session")
    parser.add_argument("--evidence", help="Observed transport outcome")
    parser.add_argument(
        "--report",
        type=Path,
        help="UTF-8 RetroReport JSON from the bound worker. See output_schema in the packet.",
    )
    parser.add_argument(
        "--usage-file", type=Path, help="Optional provider usage from the bound native session"
    )
    return parser


def init(root: Path, args: argparse.Namespace) -> dict[str, Any]:
    require(args.request, "Provide a stable request ID")
    source = (args.source_workspace or root).resolve()
    config = process_config(root, args.config)
    intake = {
        "source": str(source),
        "run": args.source_run,
        "file": args.source_file,
        "task": args.task,
        "source_process": args.source_process,
        "analysis_only": args.analysis_only,
        "config": str(config),
        "variant": args.variant,
    }
    db = current_database()
    run_id = engine.identifier("meta-retro", args.request)
    if db.processes.exists(root, run_id):
        prior = db.processes.get(root, run_id)
        require(prior.subject["intake"] == intake, "Request ID already bound to another source")
        return engine.status(prior)
    selected = load_process_config(root, config)
    materials: list[SourceMaterial] = []
    gaps = []
    try:
        if args.source_file:
            materials.append(
                supplied_material(source, args.source_file, args.source_process, registry=root)
            )
        elif args.source_run:
            materials.append(workflow_material(source, args.source_run, db))
        else:
            gaps.append("No session excerpt, file or workflow run was supplied")
    except (OSError, ValueError, LookupError) as exc:
        gaps.append(str(exc))
    role = improvement_profile(selected, "retro")
    packet = context.build(
        selected,
        root,
        role,
        "retro",
        "meta-retro",
        {
            "source": {"task": args.task},
            **({"scope_files": [args.source_file]} if args.source_file else {}),
        },
    )
    subject = {
        "intake": intake,
        "workspace": str(root),
        "variant": args.variant or selected["_project"]["data"]["id"],
        "project": selected["_project"]["data"]["id"],
        "mode": "analysis-only" if args.analysis_only else "record",
        "sources": [m.model_dump(mode="json") for m in materials],
        "gaps": gaps,
        "packet": packet,
        "profile": role,
        "runner": selected["profiles"][role]["runner"],
    }
    return engine.status(
        engine.start(root, "meta-retro", args.request, subject, config.parent / "graphs")
    )


def assignment(run: ProcessRun, dispatch: str) -> RetroAssignment:
    return RetroAssignment.model_validate_json(
        json.dumps(
            {
                "variant": run.subject["variant"],
                "dispatch": dispatch,
                "mode": run.subject["mode"],
                "sources": [m["source"] for m in run.subject["sources"]],
            }
        )
    )


def operate(args: argparse.Namespace) -> dict[str, Any]:
    root = args.workspace.resolve()
    rows, usage_identity = improvement_usage.read(args.usage_file, args.action)
    if args.action == "init":
        return init(root, args)
    require(args.run, "Select a Retro process with --run")
    db = current_database()
    run = db.processes.get(root, args.run)
    require(run.process == "meta-retro", "Run is not a standalone retrospective")
    if args.action == "history":
        return {"run_id": args.run, "history": db.processes.history(root, args.run)}
    if args.action == "status":
        return engine.status(run) | {
            "report": run.state.facts.get("report"),
            "receipt": run.state.facts.get("receipt"),
            "usage": improvement_usage.process_usage(run),
        }
    if args.action == "packet":
        attempt = engine.active(run, "retro", args.dispatch)
        require(
            attempt.status == "running" and attempt.handle == args.handle and args.handle,
            "Need a bound, running ticket and matching handle",
        )
        intake = run.subject["intake"]
        if intake["file"] and run.subject["sources"]:
            current = supplied_material(
                Path(intake["source"]), intake["file"], intake["source_process"], registry=root
            )
            require(
                current.facts == run.subject["sources"][0]["facts"],
                "Supplied source changed since intake",
            )
        return {
            "run_id": run.run_id,
            "dispatch": attempt.dispatch,
            "profile": run.subject["profile"],
            "context": run.subject["packet"],
            "mode": run.subject["mode"],
            "variant": run.subject["variant"],
            "registry_workspace": str(root),
            "source_workspace": run.subject["intake"]["source"],
            "gaps": run.subject["gaps"],
            "sources": [
                worker_material(SourceMaterial.model_validate_json(json.dumps(m)))
                for m in run.subject["sources"]
            ],
        } | report_contract("meta-retro")
    require(args.request, "Provide a stable transition request ID")
    report = RetroReport.model_validate_json(args.report.read_bytes()) if args.report else None
    inputs = {
        "handle": args.handle,
        "dispatch": args.dispatch,
        "evidence": args.evidence,
        "report": graph_identity(report.model_dump(mode="json")) if report else None,
        **usage_identity,
    }

    def apply(record: ProcessRun, selected: engine.Offer) -> dict[str, Any]:
        if args.action != "report":
            result = control(root, record, selected, args.action, inputs)
            if args.action in {"claim", "not-sent"}:
                packet = record.subject["packet"]
                result.update(
                    profile=record.subject["profile"],
                    model=packet["model"],
                    adapter=packet["profile"]["adapter"],
                )
            elif args.action == "bind":
                db.retro.register_assignment(root, assignment(record, result["dispatch"]))
            elif args.action == "stopped":
                db.retro.revoke_assignment(root, result["dispatch"])
            return result
        attempt = engine.active(record, "retro", args.dispatch)
        require(
            report is not None
            and attempt.status == "running"
            and attempt.handle == args.handle
            and args.handle,
            "Return report from the bound Retro worker",
        )
        assert report is not None
        improvement_usage.receive(
            attempt,
            rows,
            record,
            runner=record.subject.get("runner", "native"),
        )
        assigned = assignment(record, attempt.dispatch)
        assigned.validate_report(report)
        receipt = (
            db.retro.submit(root, assigned.dispatch, report, variant=assigned.variant)
            if assigned.mode == "record"
            else None
        )
        record.state.facts.update(
            report=report.model_dump(mode="json"),
            receipt=receipt.model_dump(mode="json") if receipt else None,
        )
        attempt.status, attempt.outcome = "done", "reported"
        record.state.terminal = "completed"
        return {
            "run_id": record.run_id,
            **record.state.facts,
            "usage": improvement_usage.process_usage(record),
        }

    return engine.change(
        root,
        "meta-retro",
        args.run,
        args.request,
        args.action,
        inputs,
        apply,
        reconcile_dispatch=True,
    )


def execute(args: argparse.Namespace) -> int:
    try:
        emit_json(operate(args))
        return 0
    except (Invalid, ValueError, OSError, LookupError) as exc:
        emit_error("retro_run", str(exc))
        return 1
