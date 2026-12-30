"""Read the controller's registry and submit observations from a Retro assignment."""

import argparse
import sqlite3
import sys
from pathlib import Path
from typing import get_args

from pydantic import TypeAdapter, ValidationError

from factory import file_reader
from factory.cli_output import CLI_ERROR_GUIDANCE, emit_error, emit_json, json_mode
from factory.database.provider import current_database
from factory.diagnostics.records import error_code
from factory.paths import FACTORY_ROOT
from factory.runtime.observability.cli import display_usage, project_usage
from factory.runtime.retro.models import (
    Decision,
    FindingStatus,
    Identifier,
    RetroError,
    RetroReport,
)
from factory.runtime.workflow_config import load_config
from factory.runtime.workflow_core import Invalid
from factory.validation import validation_message

IDENTIFIER = TypeAdapter[Identifier](Identifier)
REPORT = TypeAdapter[RetroReport](RetroReport)


def _identifier(value: str) -> str:
    try:
        return IDENTIFIER.validate_python(value)
    except ValidationError:
        raise argparse.ArgumentTypeError("expected a registry identifier") from None


def build_parser(parser: argparse.ArgumentParser) -> argparse.ArgumentParser:
    parser.add_argument(
        "--workspace", type=Path, default=Path.cwd(), help="Permanent controller root"
    )
    parser.add_argument(
        "--variant", type=_identifier, help="Factory variant; defaults to the installed project ID"
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=FACTORY_ROOT / "factory.yaml",
        help="Controller configuration for the default variant",
    )
    operations = parser.add_subparsers(dest="operation", title="commands", required=True)

    listing = operations.add_parser("list")
    listing.add_argument("--process", type=_identifier, help="Limit to this source process")
    listing.add_argument(
        "--status", choices=get_args(FindingStatus.__value__), help="Finding status"
    )
    listing.add_argument(
        "--decision", choices=get_args(Decision.__value__), help="Most recent decision"
    )
    listing.add_argument("--limit", type=int, default=20, help="Number of records, 1 to 200")
    listing.add_argument(
        "--offset",
        type=int,
        default=0,
        help="Number of records to skip, from 0 through 9223372036854775807",
    )

    search = operations.add_parser("search")
    search.add_argument("query", help="Words describing a symptom, condition, or operation")
    search.add_argument("--process", type=_identifier, help="Limit to this source process")
    search.add_argument("--limit", type=int, default=3, help="Number of matches, 1 to 200")

    show = operations.add_parser("show")
    show.add_argument("finding_id", type=_identifier, nargs="?", help="Exact finding ID")
    show.add_argument("--run", help="Read local measured usage for an exact run")
    show.add_argument("--source", type=_identifier, help="Look up an exact episode in this source")
    show.add_argument("--episode", help="Stable episode key; requires --source")

    submit = operations.add_parser("submit")
    submit.add_argument(
        "--dispatch", required=True, type=_identifier, help="Issued Retro dispatch ID"
    )
    submit.add_argument(
        "--report", required=True, type=Path, help="Structured Retro report as JSON"
    )
    return parser


def _read_report(path: Path) -> RetroReport:
    try:
        return REPORT.validate_json(file_reader.read_bytes(path))
    except ValidationError as exc:
        raise RetroError("retro_report", validation_message("Retro report", exc, REPORT)) from None


def _execute(args: argparse.Namespace) -> tuple[object, str]:
    root = args.workspace.resolve()
    if args.operation == "show" and args.run is not None:
        return _show(args, root, args.variant)
    variant = args.variant
    if variant is None:
        variant = load_config(args.config)["_project"]["data"]["id"]
    repository = current_database().retro
    if args.operation == "list":
        findings = repository.list_findings(
            root,
            variant,
            process=args.process,
            status=args.status,
            decision=args.decision,
            limit=args.limit,
            offset=args.offset,
        )
        return (
            [finding.model_dump(mode="json") for finding in findings],
            "\n".join(
                f"{item.finding_id}  {item.status}  {item.process}  {item.symptom}"
                for item in findings
            ),
        )
    if args.operation == "search":
        matches = repository.search(
            root,
            variant,
            args.query,
            process=args.process,
            limit=args.limit,
        )
        return (
            [match.model_dump(mode="json") for match in matches],
            "\n".join(
                f"{hit.finding.finding_id}  {hit.finding.status}  {hit.snippet}" for hit in matches
            ),
        )
    if args.operation == "show":
        return _show(args, root, variant)
    report = _read_report(args.report)
    receipt = repository.submit(root, args.dispatch, report, variant=variant)
    return (
        receipt.model_dump(mode="json"),
        "\n".join(
            [
                f"Recorded report {receipt.dispatch}",
                *(record.finding_id for record in receipt.observations),
            ]
        ),
    )


def _show(args: argparse.Namespace, root: Path, variant: str | None) -> tuple[object, str]:
    if args.run is not None:
        if any(
            value is not None for value in (args.finding_id, args.source, args.episode, variant)
        ):
            raise RetroError("retro_arguments", "--run selects usage in the controlling project")
        config = None if args.config == FACTORY_ROOT / "factory.yaml" else str(args.config)
        try:
            usage = project_usage(root, args.run, config)
        except Invalid as exc:
            raise RetroError("retro_usage_unavailable", str(exc)) from None
        return usage.model_dump(mode="json"), display_usage(usage)
    assert variant is not None
    repository = current_database().retro
    if args.finding_id is not None and args.source is None and args.episode is None:
        result = repository.show(root, variant, args.finding_id)
        if result is None:
            raise RetroError("retro_not_found", "Finding does not exist in the selected variant")
        return result.model_dump(mode="json"), result.model_dump_json(indent=2)
    if args.finding_id is None and args.source is not None and args.episode:
        episode = repository.find_episode(root, variant, args.source, args.episode)
        if episode is None:
            raise RetroError("retro_not_found", "Episode does not exist in the selected source")
        return episode.model_dump(mode="json"), episode.finding_id
    raise RetroError("retro_arguments", "Use a finding ID, --run, or both --source and --episode")


def run(args: argparse.Namespace) -> int:
    try:
        result, display = _execute(args)
    except RetroError as exc:
        error: dict[str, object] = {"code": exc.code, "message": str(exc)}
        if exc.finding_id is not None:
            error.update(finding_id=exc.finding_id, current_revision=exc.revision)
        if action := CLI_ERROR_GUIDANCE.get(exc.code):
            error["next_action"] = action
        if json_mode.get():
            emit_json({"ok": False, "error": error})
        else:
            print(f"BLOCKED: {exc}", file=sys.stderr)
        return 1
    except sqlite3.Error as exc:
        message = "The Retro registry is unreadable. Its existing data was preserved."
        if json_mode.get():
            emit_error(error_code(exc), message)
        else:
            print(f"BLOCKED: {message}", file=sys.stderr)
        return 1
    if json_mode.get():
        emit_json({"ok": True, "result": result})
    else:
        print(display or "No findings.")
    return 0
