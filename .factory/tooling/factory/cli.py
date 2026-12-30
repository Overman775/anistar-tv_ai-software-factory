"""Project-local factory commands and their discoverable help."""

from __future__ import annotations

import argparse
import sqlite3
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from functools import partial
from pathlib import Path

from pydantic import ValidationError

from factory import ocr_cli
from factory.adapters import acpx_adapter
from factory.cli_help import (
    ArgumentParser,
    children,
    describe,
    path_for,
    render_help,
    topic_names,
)
from factory.cli_output import (
    LAUNCHER,
    configure_process_io,
    emit_error,
    emit_json,
    json_requested,
    output_mode,
)
from factory.cli_topics import ERROR_GUIDANCE, command_summary, help_details
from factory.context import context
from factory.decompose import generate_task_graph, source_lock
from factory.diagnostics.records import error_code
from factory.gates import catalog
from factory.github import fetch_note, fetch_recent_notes
from factory.installation import diagnose, install_arguments, update_arguments
from factory.integrations import cli as integrations_cli
from factory.integrations import visibility
from factory.isolated_runs.arguments import build_parser as run_arguments
from factory.locations import Installation, resolve_project
from factory.planning import validate_plan
from factory.processes import cli as process_cli
from factory.processes import improvement_run, retro_run
from factory.project import project
from factory.project.initialize import initialize, require_trust
from factory.project.profile_io import use_project_locations
from factory.review import (
    policy_import,
    preview_cli,
    review_run,
    rules_cli,
    run_tool_checks,
    validate_review_protocol,
)
from factory.runtime import workflow_cli
from factory.runtime.knowledge import cli as lessons
from factory.runtime.observability import cli as telemetry
from factory.runtime.retro import cli as retro
from factory.runtime.workflow_core import Invalid, require
from factory.runtime.workspace import preview_installed_workspace

type Handler = Callable[[argparse.Namespace], int | None]
type ParserHandler = Callable[[argparse.Namespace, argparse.ArgumentParser], int | None]
type Configure = Callable[[argparse.ArgumentParser], argparse.ArgumentParser]


@dataclass(frozen=True)
class Command:
    name: str
    configure: Configure
    bind: Callable[[argparse.ArgumentParser], Handler]


@dataclass(frozen=True)
class Group:
    name: str
    commands: tuple[Command | Group, ...]


def command(name: str, configure: Configure, run: Handler) -> Command:
    return Command(name, configure, lambda _parser: run)


def parser_command(name: str, configure: Configure, run: ParserHandler) -> Command:
    def bind(parser: argparse.ArgumentParser) -> Handler:
        return lambda args: run(args, parser)

    return Command(name, configure, bind)


def _runs(args: argparse.Namespace) -> int | None:
    from factory.isolated_runs.cli import execute

    return execute(args)


def routes() -> tuple[Command | Group, ...]:
    return (
        parser_command("workflow", workflow_cli.build_parser, workflow_cli.run),
        command("runs", run_arguments, _runs),
        parser_command("checks", partial(workflow_cli.build_parser, checks=True), workflow_cli.run),
        parser_command("lessons", lessons.command_parser, lessons.run),
        command("retro", retro.build_parser, retro.run),
        Group(
            "self-improvement",
            (command("run", improvement_run.build_parser, improvement_run.execute),),
        ),
        Group("meta-retro", (command("run", retro_run.build_parser, retro_run.execute),)),
        parser_command("project", project.build_parser, project.run),
        parser_command("context", context.build_parser, context.run),
        command("catalog", catalog.build_parser, catalog.run),
        command("telemetry", telemetry.build_parser, telemetry.run),
        parser_command("acpx", acpx_adapter.build_parser, acpx_adapter.run),
        Group(
            "ocr",
            (
                command(
                    "install", ocr_cli.build_install_parser, partial(ocr_cli.run, install=True)
                ),
                command(
                    "diagnose", ocr_cli.build_diagnose_parser, partial(ocr_cli.run, install=False)
                ),
            ),
        ),
        Group(
            "integrations",
            tuple(
                command(
                    mode,
                    partial(integrations_cli.build_parser, mode=mode),
                    partial(integrations_cli.run, mode=mode),
                )
                for mode in integrations_cli.MODES
            ),
        ),
        Group(
            "planning",
            (
                command("validate", validate_plan.build_parser, validate_plan.run),
                command("run", process_cli.build_parser, partial(process_cli.execute, "planning")),
            ),
        ),
        Group(
            "decompose",
            (
                command("run", process_cli.build_parser, partial(process_cli.execute, "decompose")),
                command("graph", generate_task_graph.build_parser, generate_task_graph.run),
                command("source-lock", source_lock.build_parser, source_lock.run),
            ),
        ),
        Group(
            "review",
            (
                command("run", review_run.build_parser, review_run.run),
                command("rules", rules_cli.build_parser, rules_cli.run),
                command("preview", preview_cli.build_parser, preview_cli.run),
                command("policy-import", policy_import.build_parser, policy_import.run),
                command(
                    "validate",
                    validate_review_protocol.build_parser,
                    validate_review_protocol.run,
                ),
                command("checks", run_tool_checks.build_parser, run_tool_checks.run),
            ),
        ),
        Group(
            "pr",
            (
                command("note", fetch_note.build_parser, fetch_note.run),
                command(
                    "recent-notes",
                    fetch_recent_notes.build_parser,
                    fetch_recent_notes.run,
                ),
            ),
        ),
    )


def add_routes(
    subcommands: argparse._SubParsersAction[argparse.ArgumentParser],
    path: tuple[str, ...],
    commands: tuple[Command | Group, ...],
) -> None:
    for command in commands:
        command_path = (*path, command.name)
        summary = command_summary(command_path)
        parser = subcommands.add_parser(command.name, help=summary)
        if isinstance(command, Group):
            children = parser.add_subparsers(required=True, title="commands", metavar="COMMAND")
            add_routes(children, command_path, command.commands)
        else:
            command.configure(parser)
            parser.set_defaults(_factory_handler=command.bind(parser))


def build_parser(*, installed: bool = False) -> argparse.ArgumentParser:
    launcher = "factory" if installed else LAUNCHER
    parser: argparse.ArgumentParser = ArgumentParser(
        prog=launcher,
        description=help_details(()).description,
        epilog=f"Start with `{launcher} help agents`. Use `{launcher} help --json` for the command catalog.",
        allow_abbrev=False,
    )
    subcommands = parser.add_subparsers(
        dest="_factory_command", title="commands", metavar="COMMAND"
    )
    help_parser = subcommands.add_parser("help", help=command_summary(("help",)))
    help_parser.add_argument("path", nargs="*", metavar="COMMAND_OR_TOPIC")
    help_parser.set_defaults(
        _factory_handler=lambda args: render_help(parser, args.path, as_json=args.json)
    )
    help_parser.epilog = "Topics: " + ", ".join(topic_names()) + "."
    setup = subcommands.add_parser("setup", help=command_summary(("setup",)))
    setup.set_defaults(
        _factory_handler=lambda _args: setup.error("Use the project launcher to set up Python")
    )

    install = subcommands.add_parser("install", help=command_summary(("install",)))
    install_arguments(install)
    install.set_defaults(
        _factory_handler=lambda _args: install.error(
            "Use the original downloaded launcher to install"
        )
    )
    if installed:
        update = subcommands.add_parser(
            "update", help=command_summary(("update",)), allow_abbrev=False
        )
        update_arguments(update)
        update.set_defaults(
            _factory_handler=lambda _args: update.error("Use the installed launcher")
        )
        doctor = subcommands.add_parser("doctor", help=command_summary(("doctor",)))
        doctor.set_defaults(
            _factory_handler=lambda _args: doctor.error("Use the installed Factory launcher")
        )

    add_routes(subcommands, path_for(parser), routes())
    if installed:
        children(parser)["workflow"].set_defaults(config=None)
        children(parser)["acpx"].set_defaults(config=None)
        children(parser)["runs"].set_defaults(config=None)
        children(parser)["project"].set_defaults(config=None)
    prepare_help(parser)
    return parser


def prepare_help(
    parser: argparse.ArgumentParser, ancestors: tuple[argparse.ArgumentParser, ...] = ()
) -> None:
    describe(parser, ancestors)
    for child in dict.fromkeys(children(parser).values()):
        prepare_help(child, (*ancestors, parser))


def normalize_help_args(args: list[str]) -> list[str]:
    # The help path has variable length, so argparse cannot intermix it with options.
    before_delimiter = args.index("--") if "--" in args else len(args)
    options = args[:before_delimiter]
    remaining = [arg for arg in options if arg != "--json"]
    if remaining[:1] == ["help"] and len(remaining) != len(options):
        return ["--json", *remaining, *args[before_delimiter:]]
    return args


def _installed_project(installation: Installation, args: argparse.Namespace) -> int:
    settings = installation.method / "factory.yaml"
    require(
        args.config is None or Path(args.config).absolute() == settings,
        "Use the selected method settings",
    )
    if args.action == "init":
        emit_json({"ok": True, "result": initialize(installation, args)})
        return 0
    workspace = Path(args.workspace)
    if args.action == "skill":
        visibility.check_shared_graphify(installation, workspace, Path(args.path))
        if args.json:
            emit_json({"ok": True, "result": {"path": args.path}})
        return 0
    require(args.action in {"checks", "context", "review-policy"}, "Unsupported project command")
    locations = resolve_project(installation, workspace)
    require(locations is not None, "Run factory project init to attach and approve this checkout.")
    assert locations is not None
    # Review reads the accepted Git revision even when the working policy has changed.
    if args.action == "checks" or (args.action == "context" and args.process != "code-review"):
        require_trust(locations)
    args.config = str(settings)
    args.workspace = locations.workspace.root.path
    with use_project_locations(locations):
        return args._factory_handler(args) or 0


def _installed_command(installation: Installation, args: argparse.Namespace) -> int:
    # Installed commands enter only through explicitly bound activation routes.
    if args._factory_command == "doctor":
        return diagnose(installation, as_json=args.json)
    if args._factory_command == "project":
        return _installed_project(installation, args)
    if args._factory_command == "workflow" and args.action == "prepare-workspace" and args.dry_run:
        require(
            args.config is None or Path(args.config) == installation.method / "factory.yaml",
            "Use the selected method",
        )
        selection = preview_installed_workspace(installation, Path(args.workspace))
        emit_json({"ok": True, "result": selection})
        return 0
    if args._factory_command == "lessons":
        with lessons.installed_controller(installation, args.workspace):
            return args._factory_handler(args) or 0
    acpx_setup = args._factory_command == "acpx" and args.action in {"doctor", "setup"}
    if args._factory_command in {"integrations", "ocr"} or acpx_setup:
        from factory.database.sqlite.adapter import use_project_store

        workspace = Path(args.workspace) if acpx_setup else Path.cwd()
        locations = resolve_project(installation, workspace)
        require(locations is not None, "Attach this project before maintaining its integrations")
        if acpx_setup:
            settings = installation.method / "factory.yaml"
            require(
                args.config is None or Path(args.config).absolute() == settings,
                "Use the selected method settings",
            )
            args.config = str(settings)
            args.workspace = str(workspace.resolve(strict=True))
        assert locations is not None
        with use_project_store(locations), use_project_locations(locations):
            return args._factory_handler(args) or 0
    if args._factory_command == "runs":
        from factory.isolated_runs.cli import execute_installed

        return execute_installed(installation, args)
    if args._factory_command == "telemetry":
        return telemetry.execute_installed(installation, args)
    raise Invalid("Installed command requires the bound project storage adapter")


def main(argv: Sequence[str] | None = None, *, installation_home: Path | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    args = normalize_help_args(args)
    as_json = json_requested(args)
    with output_mode(as_json):
        try:
            installation = (
                Installation.source()
                if installation_home is None
                else Installation.installed(installation_home, cli_file=Path(__file__))
            )
            parser = build_parser(installed=not installation.is_source)
            namespace = parser.parse_args(args, namespace=argparse.Namespace(json=as_json))
            handler: Handler | None = getattr(namespace, "_factory_handler", None)
            if handler is None:
                parser.print_help()
                return 0
            if not installation.is_source and namespace._factory_command != "help":
                return _installed_command(installation, namespace)
            return handler(namespace) or 0
        except Exception as exc:
            if as_json:
                report_error(exc)
            elif isinstance(exc, (OSError, ValueError, KeyError)):
                print(f"BLOCKED: {exc}", file=sys.stderr)
            else:
                raise
            return 1


def report_error(exc: Exception) -> None:
    code = error_code(exc)
    if isinstance(exc, ValidationError):
        message = "Input does not match the command contract."
    elif isinstance(exc, (OSError, ValueError, KeyError)):
        message = str(exc)
    elif isinstance(exc, sqlite3.Error):
        message = "The command could not access its SQLite data."
    else:
        message = "The command failed while processing its inputs or runtime state."
    emit_error(code, message, next_action=ERROR_GUIDANCE.get(code))


if __name__ == "__main__":
    configure_process_io(sys.argv[1:])
    if sys.argv[1:2] == ["--_factory-home"]:
        sys.exit(main(sys.argv[3:], installation_home=Path(sys.argv[2])))
    sys.exit(main())
