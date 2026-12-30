"""Read local telemetry or send traces and diagnostic logs to configured OTLP receivers."""

import argparse
import json
import sqlite3
import sys
from dataclasses import asdict
from pathlib import Path

from factory.cli_output import emit_error, emit_json
from factory.contracts.runs import RunUsage, UsageTime, UsageWait
from factory.database.provider import current_database
from factory.database.sqlite.adapter import use_project_store
from factory.isolated_runs.binding import source_binding
from factory.isolated_runs.project import config_location, control_root
from factory.isolated_runs.service import require_owner
from factory.locations import Installation, ProjectLocations, resolve_project
from factory.project.initialize import require_trust
from factory.project.profile_io import (
    bound_project_locations,
    configured_policy,
    use_project_locations,
)
from factory.runtime.observability.export_policy import DeliveryScope
from factory.runtime.observability.journal_logs import journal_lines, journal_records
from factory.runtime.observability.timeline import timeline
from factory.runtime.workflow_core import Invalid, require
from factory.secret_reader import SecretReader

_PROJECT_REQUIRED = (
    "Select an attached controlling checkout with an approved project profile "
    "and the required committed Git objects available locally."
)


def _owner_checkout(workspace: Path) -> Path:
    root = control_root(str(workspace))
    require_owner(root)
    return root


def _checkout_project(root: Path, config: str | None) -> str:
    return configured_policy(config_location(root, config), root)["data"]["id"]


def project_usage(workspace: Path, run: str, config: str | None) -> RunUsage:
    """Authorize the controlling checkout before reading its selected project."""
    try:
        root = _owner_checkout(workspace)
    except ValueError, OSError, sqlite3.Error:
        raise Invalid("Could not bind usage to the selected controlling checkout") from None
    return _checkout_usage(root, run, config)


def _checkout_usage(root: Path, run: str, config: str | None) -> RunUsage:
    """Read usage after the command has authorized its controlling checkout."""
    from factory.control.service import read_run_usage

    try:
        project = _checkout_project(root, config)
    except ValueError, OSError, sqlite3.Error:
        raise Invalid("Could not bind usage to the selected controlling checkout") from None
    return read_run_usage(root, run, project, reader=current_database().observations)


def _known(number: int | float | None) -> str:
    return str(number) if number is not None else "unknown"


def _duration(value: UsageTime) -> str:
    seconds = f"{value.seconds:.2f} s" if value.seconds is not None else "unknown"
    return f"{seconds} ({value.measured}/{value.eligible} measured)"


def _format_waits(view: dict[str, UsageWait]) -> str:
    return (
        ", ".join(
            f"{reason} {_known(wait.measured_seconds)} s ({wait.incomplete} incomplete)"
            for reason, wait in sorted(view.items())
        )
        or "none recorded"
    )


def display_usage(view: RunUsage) -> str:
    totals = view.token_usage
    charged: dict[str, float] = {}
    for receipt in view.receipts:
        if receipt.charge is not None:
            currency = receipt.charge.currency
            charged[currency] = charged.get(currency, 0.0) + receipt.charge.amount
    amounts = ", ".join(f"{amount:g} {unit}" for unit, amount in sorted(charged.items()))
    states = ", ".join(f"{run} {outcome}" for run, outcome in view.outcomes.items())
    waits = []
    for run, evidence in sorted(view.waits.items()):
        waits.append(f"  {run}: {_format_waits(evidence.run)}")
        if evidence.workers:
            waits.append(f"  {run}: worker wait evidence for {len(evidence.workers)} dispatches")
    return "\n".join(
        [
            f"{states} · project {view.project_id}",
            f"Tokens: {_known(totals.tokens)} ({_known(totals.unallocated_tokens)} unallocated)",
            f"Coverage: {totals.measured_receipts}/{totals.observed_receipts} observed receipts; "
            f"{totals.measured_attempts}/{totals.eligible_attempts} attempts with allocated totals",
            f"Charged: {amounts or 'unknown'}; tariff estimate: unavailable",
            f"Elapsed: {_duration(view.elapsed)}; attempts: {_duration(view.attempt_time)}; "
            f"commands: {_duration(view.command_time)}",
            f"Wait evidence: {len(view.waits)}/{len(view.outcomes)} runs",
            *waits,
            f"Model responses: {_known(view.model_responses)} total; "
            f"{_known(view.parent_model_responses)} parent; "
            f"{_known(view.parent_wait_model_responses)} during parent waits",
            f"Teacher after archive: {len(view.teacher_jobs)} recorded jobs",
            *(f"Gap: {gap}" for gap in view.gaps),
        ]
    )


def build_parser(
    parser: argparse.ArgumentParser | None = None,
) -> argparse.ArgumentParser:
    parser = parser or argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", type=Path, default=Path.cwd())
    parser.add_argument(
        "--follow", action="store_true", help="Poll for new observations until stopped"
    )
    parser.add_argument(
        "--consumer", default="default", help="Checkpoint name within this endpoint"
    )
    parser.add_argument(
        "--env-file", type=Path, help="Read fallback credential values from this file"
    )
    commands = parser.add_subparsers(dest="command")
    show = commands.add_parser("show", help="Read local workflow observations as JSON")
    show.add_argument("--workspace", type=Path, default=argparse.SUPPRESS)
    show.add_argument("--run", required=True)
    show.add_argument("--dispatch")
    journal = commands.add_parser(
        "journal", help="Write a snapshot of local diagnostics as OTLP JSON lines"
    )
    journal.add_argument("--workspace", type=Path, default=argparse.SUPPRESS)
    return parser


def main(*, secrets: SecretReader | None = None) -> int:
    return run(build_parser().parse_args(), secrets=secrets)


def _installed_policy(locations: ProjectLocations) -> tuple[str, str]:
    policy = require_trust(locations)
    return policy["data"]["id"], policy["hash"]


def execute_installed(installation: Installation, args: argparse.Namespace) -> int:
    try:
        root = _owner_checkout(args.workspace)
        locations = resolve_project(installation, root)
        require(locations is not None, "Attach this checkout with factory project init")
        assert locations is not None
        project, policy_hash = _installed_policy(locations)
    except OSError, ValueError, sqlite3.Error:
        return _failure(
            args.json,
            "invalid_operation",
            _PROJECT_REQUIRED,
        )

    def authorize() -> None:
        from factory.runtime.observability.otlp_bridge import SinkError

        try:
            current = resolve_project(installation, _owner_checkout(root))
            if (
                current is not None
                and current == locations
                and _installed_policy(current) == (project, policy_hash)
            ):
                return
        except OSError, ValueError, sqlite3.Error:
            pass
        raise SinkError(
            f"Telemetry project authorization changed. {_PROJECT_REQUIRED}",
            code="invalid_operation",
        )

    args.workspace = root
    with use_project_store(locations), use_project_locations(locations):
        return run(args, scope=DeliveryScope(project, authorize))


def _failure(as_json: bool, code: str, message: str) -> int:
    if as_json:
        emit_error(code, message)
    else:
        print(message, file=sys.stderr)
    return 1


def run(
    args: argparse.Namespace,
    *,
    secrets: SecretReader | None = None,
    scope: DeliveryScope | None = None,
) -> int:
    root = args.workspace.resolve()
    as_json = getattr(args, "json", False)
    if args.command == "journal":
        try:
            store = current_database().diagnostics
            if as_json:
                emit_json(list(journal_records(root, store)))
            else:
                for line in journal_lines(root, store):
                    print(line)
        except ValueError, OSError, sqlite3.Error:
            return _failure(as_json, "journal_unavailable", "Could not export diagnostic journal")
        return 0
    if args.command == "show":
        try:
            locations = bound_project_locations(root)
            project: str | None
            if scope is not None:
                project = scope.project
            elif locations is not None and locations.run_id is not None:
                project = _checkout_project(root, None)
            elif (binding := source_binding(root)) is not None:
                project = binding.profile_id
            elif locations is not None or (root / ".factory/factory.yaml").exists():
                root = _owner_checkout(root)
                project = _checkout_project(root, None)
            else:
                project = None
            records = timeline(
                root,
                args.run,
                args.dispatch,
                reader=current_database().observations,
                expected_project=project,
            )
        except (FileNotFoundError, LookupError) as exc:
            return _failure(as_json, "observation_not_found", str(exc))
        except ValueError, OSError, sqlite3.Error:
            return _failure(
                as_json, "observations_unavailable", "Could not read workflow observations"
            )
        print(
            json.dumps(
                {"run_id": args.run, "observations": [asdict(r) for r in records]},
                ensure_ascii=False,
            )
        )
        return 0
    from factory.runtime.observability.otlp_bridge import SinkError, export, export_status

    if not as_json:
        return export(root, args.follow, args.consumer, args.env_file, secrets=secrets, scope=scope)
    try:
        status = export_status(
            root, args.follow, args.consumer, args.env_file, secrets=secrets, scope=scope
        )
    except SinkError as exc:
        message = (
            "A configured telemetry credential is missing"
            if exc.code == "missing_telemetry_credential"
            else str(exc)
        )
        emit_error(exc.code, message)
        return 1
    result = {"status": status, "consumer": args.consumer, "follow": args.follow}
    if scope is not None:
        result["project_id"] = scope.project
    emit_json(result)
    return 0
