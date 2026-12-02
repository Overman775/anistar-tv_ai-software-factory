"""Adapter for assignment-scoped actions in the shared Review command."""

from __future__ import annotations

import argparse
from typing import Any, Literal, cast

from factory.processes import engine
from factory.processes.records import Attempt, ProcessRun
from factory.review import decisions, group_diff, group_reading, grouping, grouping_owner
from factory.review.group_reading import Source, Targets
from factory.review.grouping_records import Side
from factory.runtime.workflow_core import Invalid, require

ACTIONS = (
    "group-layout",
    "group-packet",
    "group-read",
    "group-diff",
    "group-search",
    "group-submit",
    "group-checkpoint",
    "group-owner-request",
    "group-owner-answer",
)
PREFIX = "reviewer-group:"
MAIN = "reviewer-main"


def add_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--group", help="Grouped Review assignment ID, for example group-1")
    parser.add_argument(
        "--operation", type=int, help="Review operation number for group-read or group-diff"
    )
    parser.add_argument("--side", choices=("old", "new"), help="Pinned snapshot side")
    parser.add_argument("--start", type=int, help="First inclusive source or diff line")
    parser.add_argument("--end", type=int, help="Last inclusive source or diff line")
    parser.add_argument("--limit", type=int, help="Maximum source lines or search results")
    parser.add_argument("--query", help="Literal consumer search text for group-search")
    parser.add_argument(
        "--search-scope", choices=("group", "allowed"), help="Consumer search scope"
    )


def inputs(args: argparse.Namespace) -> dict[str, Any]:
    return {
        field: getattr(args, field, None)
        for field in (
            "group",
            "operation",
            "side",
            "start",
            "end",
            "limit",
            "query",
            "search_scope",
        )
    }


def offered(run: ProcessRun, node: str) -> engine.Offer | None:
    if node.startswith(PREFIX):
        require(node.removeprefix(PREFIX) in grouping.pending(run), "Review group is closed")
        return engine.Offer(node, "reviewer")
    return None


def node(group_id: str) -> str:
    return PREFIX + group_id


def _worker(run: ProcessRun, args: argparse.Namespace) -> Attempt:
    require(args.id and args.dispatch and args.handle, "Use the bound Review ticket and handle")
    worker = engine.active(run, args.id, args.dispatch)
    require(
        worker.handle == args.handle
        and (
            worker.status == "running" or worker.status == "done" and args.action == "group-submit"
        ),
        "Use the live Review assignment and its bound session",
    )
    return worker


def _group(worker: Attempt, requested: str | None) -> str:
    if worker.node == MAIN:
        return requested or "main"
    require(worker.node.startswith(PREFIX), "Grouped evidence requires a grouped Review ticket")
    group_id = worker.node.removeprefix(PREFIX)
    require(requested in {None, group_id}, "Review ticket cannot read a different group")
    return group_id


def packet(
    run: ProcessRun, worker: Attempt, package: dict[str, Any], group_id: str | None = None
) -> dict[str, Any]:
    group_id = _group(worker, group_id)
    if group_id == "main":
        layout = grouping.proposal_packet(run) or {
            **grouping.reading_catalog(run),
            "checkpoints": grouping.checkpoints(run),
        }
        return {**layout, "owner_questions": grouping_owner.continuation(run)}
    return grouping.ticket(run, group_id, worker.dispatch, package)


def read_packet(
    run: ProcessRun, args: argparse.Namespace, package: dict[str, Any]
) -> dict[str, Any]:
    return packet(run, _worker(run, args), package, args.group)


def apply(
    run: ProcessRun,
    manifest: dict[str, Any],
    args: argparse.Namespace,
    value: dict[str, Any],
    *,
    source: Source,
    targets: Targets,
    diff: str = "",
) -> dict[str, Any]:
    saved = grouping.state(run)
    require(saved["snapshot_id"] == manifest["snapshot_id"], "Review evidence snapshot differs")
    if args.action == "group-owner-answer":
        require(
            args.id and not args.dispatch and not args.handle,
            "Owner answers require the addressed request ID and owner response",
        )
        return dict(grouping_owner.answer(run, args.id, value))
    worker = _worker(run, args)
    if args.action == "group-owner-request":
        require(worker.node == MAIN, "Only the main Reviewer can address an owner question")
        evidence = {
            *saved["reads"],
            *saved["searches"],
            *(f"check:{check}" for check in run.state.facts.get("checks", {})),
        }
        return dict(
            grouping_owner.request(
                run,
                value,
                snapshot=saved["snapshot_id"],
                checkpoints=saved["checkpoints"],
                criteria=decisions.criterion_ids(manifest),
                evidence=evidence,
            )
        )
    group_id = _group(worker, args.group)
    if args.action == "group-layout":
        require(worker.node == MAIN, "Only the main Reviewer can assign groups")
        return {"groups": grouping.accept_layout(run, value)}
    if args.action == "group-submit":
        if worker.node == MAIN:
            require(
                not any(
                    attempt.status in {"reserved", "running", "unknown"}
                    for attempt in run.state.attempts.get(node(group_id), [])
                ),
                "Reconcile the outstanding helper before taking over this Review group",
            )
        result = grouping.accept_result(run, group_id, worker.dispatch, value)
        if result["status"] == "complete" and worker.node != MAIN:
            worker.status, worker.outcome = "done", "COMPLETE"
        return dict(result)
    if args.action == "group-checkpoint":
        return dict(grouping.record_checkpoint(run, group_id, value))
    if args.action == "group-diff":
        require(args.operation is not None, "Supply the Review --operation number")
        return group_diff.read_diff(
            run,
            group_id,
            args.operation,
            diff,
            start=1 if args.start is None else args.start,
            end=args.end,
            limit=500 if args.limit is None else args.limit,
        )
    require(args.side in {"old", "new"}, "Supply the pinned source --side")
    side = cast(Side, args.side)
    if args.action == "group-read":
        require(args.operation is not None, "Supply the Review --operation number")
        return group_reading.read_file(
            run,
            group_id,
            args.operation,
            side,
            read_source=source,
            start=1 if args.start is None else args.start,
            end=args.end,
            limit=500 if args.limit is None else args.limit,
        )
    if args.action == "group-search":
        scope = cast(Literal["group", "allowed"], args.search_scope or "group")
        require(scope == "group" or worker.node == MAIN, "Only the main Reviewer can expand search")
        return group_reading.search(
            run,
            group_id,
            args.query or "",
            side,
            scope,
            read_source=source,
            allowed_targets=targets,
            limit=100 if args.limit is None else args.limit,
        )
    raise Invalid("Unknown grouped Review action")
