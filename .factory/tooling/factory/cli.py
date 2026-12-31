"""Project-local factory commands and their discoverable help."""

from __future__ import annotations

import argparse
import sqlite3
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Literal

from pydantic import ValidationError

from factory.cli_help import (
    ArgumentParser,
    path_for,
    prepare_help,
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
from factory.diagnostics.records import error_code
from factory.installation import diagnose, install_arguments, update_arguments
from factory.integrations import MODES, Mode
from factory.locations import Installation, resolve_project
from factory.runtime.workflow_core import Invalid, require

type Handler = Callable[[argparse.Namespace], int | None]


@dataclass(frozen=True)
class Command:
    name: str
    bind: Callable[[argparse.ArgumentParser], Handler]


@dataclass(frozen=True)
class Group:
    name: str
    commands: tuple[Command | Group, ...]


def _workflow(parser: argparse.ArgumentParser, *, checks: bool = False) -> Handler:
    from factory.runtime import workflow_cli

    workflow_cli.build_parser(parser, checks=checks)
    return lambda args: workflow_cli.run(args, parser)


def _runs(parser: argparse.ArgumentParser) -> Handler:
    from factory.isolated_runs.arguments import build_parser

    def run(args: argparse.Namespace) -> int | None:
        from factory.isolated_runs.cli import execute

        return execute(args)

    build_parser(parser)
    return run


def _process(name: Literal["planning", "decompose"], parser: argparse.ArgumentParser) -> Handler:
    from factory.processes import cli

    cli.build_parser(parser)
    return partial(cli.execute, name)


def _ocr(parser: argparse.ArgumentParser, *, install: bool) -> Handler:
    from factory import ocr_cli

    configure = ocr_cli.build_install_parser if install else ocr_cli.build_diagnose_parser
    configure(parser)
    return partial(ocr_cli.run, install=install)


def _integration(mode: Mode, parser: argparse.ArgumentParser) -> Handler:
    from factory.integrations import cli

    cli.build_parser(parser, mode=mode)
    return partial(cli.run, mode=mode)


def _lessons(parser: argparse.ArgumentParser) -> Handler:
    from factory.runtime.knowledge import cli

    cli.command_parser(parser)
    return lambda args: cli.run(args, parser)


def _retro(parser: argparse.ArgumentParser) -> Handler:
    from factory.runtime.retro import cli

    cli.build_parser(parser)
    return cli.run


def _improvement(parser: argparse.ArgumentParser) -> Handler:
    from factory.processes import improvement_run

    improvement_run.build_parser(parser)
    return improvement_run.execute


def _meta_retro(parser: argparse.ArgumentParser) -> Handler:
    from factory.processes import retro_run

    retro_run.build_parser(parser)
    return retro_run.execute


def _project(parser: argparse.ArgumentParser) -> Handler:
    from factory.project import project

    project.build_parser(parser)
    return lambda args: project.run(args, parser)


def _context(parser: argparse.ArgumentParser) -> Handler:
    from factory.context import context

    context.build_parser(parser)
    return lambda args: context.run(args, parser)


def _catalog(parser: argparse.ArgumentParser) -> Handler:
    from factory.gates import catalog

    catalog.build_parser(parser)
    return catalog.run


def _telemetry(parser: argparse.ArgumentParser) -> Handler:
    from factory.runtime.observability import cli

    cli.build_parser(parser)
    return cli.run


def _acpx(parser: argparse.ArgumentParser) -> Handler:
    from factory.adapters import acpx_adapter

    acpx_adapter.build_parser(parser)
    return lambda args: acpx_adapter.run(args, parser)


def _validate_plan(parser: argparse.ArgumentParser) -> Handler:
    from factory.planning import validate_plan

    validate_plan.build_parser(parser)
    return validate_plan.run


def _task_graph(parser: argparse.ArgumentParser) -> Handler:
    from factory.decompose import generate_task_graph

    generate_task_graph.build_parser(parser)
    return generate_task_graph.run


def _source_lock(parser: argparse.ArgumentParser) -> Handler:
    from factory.decompose import source_lock

    source_lock.build_parser(parser)
    return source_lock.run


def _review(parser: argparse.ArgumentParser) -> Handler:
    from factory.review import review_run

    review_run.build_parser(parser)
    return review_run.run


def _review_rules(parser: argparse.ArgumentParser) -> Handler:
    from factory.review import rules_cli

    rules_cli.build_parser(parser)
    return rules_cli.run


def _review_preview(parser: argparse.ArgumentParser) -> Handler:
    from factory.review import preview_cli

    preview_cli.build_parser(parser)
    return preview_cli.run


def _policy_import(parser: argparse.ArgumentParser) -> Handler:
    from factory.review import policy_import

    policy_import.build_parser(parser)
    return policy_import.run


def _validate_review(parser: argparse.ArgumentParser) -> Handler:
    from factory.review import validate_review_protocol

    validate_review_protocol.build_parser(parser)
    return validate_review_protocol.run


def _review_checks(parser: argparse.ArgumentParser) -> Handler:
    from factory.review import run_tool_checks

    run_tool_checks.build_parser(parser)
    return run_tool_checks.run


def _note(parser: argparse.ArgumentParser) -> Handler:
    from factory.github import fetch_note

    fetch_note.build_parser(parser)
    return fetch_note.run


def _recent_notes(parser: argparse.ArgumentParser) -> Handler:
    from factory.github import fetch_recent_notes

    fetch_recent_notes.build_parser(parser)
    return fetch_recent_notes.run


def routes() -> tuple[Command | Group, ...]:
    return (
        Command("workflow", _workflow),
        Command("runs", _runs),
        Command("checks", partial(_workflow, checks=True)),
        Command("lessons", _lessons),
        Command("retro", _retro),
        Group("self-improvement", (Command("run", _improvement),)),
        Group("meta-retro", (Command("run", _meta_retro),)),
        Command("project", _project),
        Command("context", _context),
        Command("catalog", _catalog),
        Command("telemetry", _telemetry),
        Command("acpx", _acpx),
        Group(
            "ocr",
            (
                Command("install", partial(_ocr, install=True)),
                Command("diagnose", partial(_ocr, install=False)),
            ),
        ),
        Group("integrations", tuple(Command(mode, partial(_integration, mode)) for mode in MODES)),
        Group(
            "planning",
            (
                Command("validate", _validate_plan),
                Command("run", partial(_process, "planning")),
            ),
        ),
        Group(
            "decompose",
            (
                Command("run", partial(_process, "decompose")),
                Command("graph", _task_graph),
                Command("source-lock", _source_lock),
            ),
        ),
        Group(
            "review",
            (
                Command("run", _review),
                Command("rules", _review_rules),
                Command("preview", _review_preview),
                Command("policy-import", _policy_import),
                Command("validate", _validate_review),
                Command("checks", _review_checks),
            ),
        ),
        Group("pr", (Command("note", _note), Command("recent-notes", _recent_notes))),
    )


def bind_command(command: Command, installed: bool, parser: argparse.ArgumentParser) -> None:
    parser.set_defaults(_factory_handler=command.bind(parser))
    if installed and command.name in {"workflow", "acpx", "runs", "project"}:
        parser.set_defaults(config=None)


def add_routes(
    subcommands: argparse._SubParsersAction[argparse.ArgumentParser],
    path: tuple[str, ...],
    commands: tuple[Command | Group, ...],
    installed: bool,
) -> None:
    for command in commands:
        command_path = (*path, command.name)
        summary = command_summary(command_path)
        parser = subcommands.add_parser(command.name, help=summary)
        if isinstance(command, Group):
            children = parser.add_subparsers(required=True, title="commands", metavar="COMMAND")
            add_routes(children, command_path, command.commands, installed)
        else:
            assert isinstance(parser, ArgumentParser)
            parser.configure = partial(bind_command, command, installed and not path)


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

    add_routes(subcommands, path_for(parser), routes(), installed)
    prepare_help(parser)
    return parser


def normalize_help_args(args: list[str]) -> list[str]:
    # The help path has variable length, so argparse cannot intermix it with options.
    before_delimiter = args.index("--") if "--" in args else len(args)
    options = args[:before_delimiter]
    remaining = [arg for arg in options if arg != "--json"]
    if remaining[:1] == ["help"] and len(remaining) != len(options):
        return ["--json", *remaining, *args[before_delimiter:]]
    return args


def _installed_project(installation: Installation, args: argparse.Namespace) -> int:
    from factory.integrations import visibility
    from factory.project.initialize import initialize, require_trust
    from factory.project.profile_io import use_project_locations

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
        from factory.runtime.workspace import preview_installed_workspace

        selection = preview_installed_workspace(installation, Path(args.workspace))
        emit_json({"ok": True, "result": selection})
        return 0
    if args._factory_command == "lessons":
        from factory.runtime.knowledge import cli as lessons

        with lessons.installed_controller(installation, args.workspace):
            return args._factory_handler(args) or 0
    acpx_setup = args._factory_command == "acpx" and args.action in {"doctor", "setup"}
    if args._factory_command in {"integrations", "ocr"} or acpx_setup:
        from factory.database.sqlite.adapter import use_project_store
        from factory.project.profile_io import use_project_locations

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
        from factory.runtime.observability import cli as telemetry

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
