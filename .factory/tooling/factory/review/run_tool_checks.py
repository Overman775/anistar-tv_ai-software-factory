#!/usr/bin/env python3
"""Execute parent-selected local review commands and persist raw results."""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from pydantic import TypeAdapter, ValidationError

from factory import file_reader
from factory.checks.command import SandboxPolicy
from factory.cli_output import emit_error
from factory.database.sqlite.adapter import storage_directory
from factory.review.protocol.contracts import wire_identity
from factory.review.protocol.evidence import COMMAND_RESULT, TOOL_RESULT, command_outcome
from factory.review.protocol.shapes import CommandResult, Manifest, ReviewCommand
from factory.review.retained_evidence import EXCERPT_BYTES as EXCERPT_BYTES
from factory.review.retained_evidence import excerpt as excerpt
from factory.runtime.commands.boundary import run_project_process
from factory.runtime.commands.workspace import CheckWorkspace
from factory.runtime.workflow_core import graph_identity
from factory.validation import validation_message


def build_parser(
    parser: argparse.ArgumentParser | None = None,
) -> argparse.ArgumentParser:
    parser = parser or argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--tool-id", required=True)
    parser.add_argument(
        "--command",
        action="append",
        default=[],
        help='JSON object: {"argv":["cmd","arg"],"cwd":".","timeout_seconds":600}. Repeatable.',
    )
    parser.add_argument("--not-run-reason")
    parser.add_argument("--not-applicable-reason")
    parser.add_argument("--output", type=Path)
    return parser


def parse_args() -> argparse.Namespace:
    return build_parser().parse_args()


def load_manifest(path: Path) -> Manifest:
    from factory.project.profile_io import validate_snapshot
    from factory.review.protocol.contracts import parse_manifest

    value = parse_manifest(json.loads(file_reader.read_text(path, encoding="utf-8")))
    validate_snapshot(value["project_policy"])
    return value


def identity(manifest: Mapping[str, object]) -> dict[str, object]:
    return wire_identity(manifest)


REVIEW_COMMAND = TypeAdapter[ReviewCommand](ReviewCommand)


def parse_command(raw: str) -> tuple[list[str], str, int]:
    try:
        value = REVIEW_COMMAND.validate_json(raw)
    except ValidationError as exc:
        raise ValueError(
            validation_message("Invalid review command", exc, REVIEW_COMMAND)
        ) from None
    return value["argv"], value.get("cwd", "."), value.get("timeout_seconds", 600)


def run_command(
    argv: list[str],
    cwd: str,
    timeout_seconds: int = 600,
    *,
    log_dir: str | Path | None = None,
    on_started: Callable[[int], None] | None = None,
    declaration_cwd: str | None = None,
    env: Mapping[str, str] | None = None,
    project_root: Path | None = None,
    writable: Sequence[Path] = (),
    sandbox: SandboxPolicy | None = None,
    workspace: CheckWorkspace | None = None,
) -> CommandResult:
    log_dir = (
        Path(log_dir).resolve()
        if log_dir is not None
        else storage_directory(Path(cwd).resolve(), ".factory/memory/state/review-logs")
    )
    log_dir.mkdir(parents=True, exist_ok=True)
    folder = Path(tempfile.mkdtemp(prefix="command-", dir=log_dir))
    stdout, stderr = folder / "stdout.log", folder / "stderr.log"
    result = run_project_process(
        {
            "argv": argv,
            "cwd": cwd,
            "timeout_seconds": timeout_seconds,
            **({"sandbox": sandbox} if sandbox is not None else {}),
        },
        Path(cwd),
        stdout,
        on_started,
        stderr=stderr,
        env=env,
        project_root=project_root or Path(cwd).resolve(),
        writable=writable,
        workspace=workspace,
    )
    # Bound memory as well as the report; full output remains in the log files.
    with file_reader.open_binary(stdout) as stream:
        stdout_excerpt, stdout_truncated = excerpt(stream.read(EXCERPT_BYTES + 1))
    with file_reader.open_binary(stderr) as stream:
        stderr_excerpt, stderr_truncated = excerpt(stream.read(EXCERPT_BYTES + 1))
    return {
        "argv": argv,
        "cwd": declaration_cwd if declaration_cwd is not None else cwd,
        "timeout_seconds": timeout_seconds,
        **result,
        "stdout_path": str(stdout),
        "stderr_path": str(stderr),
        "stdout_excerpt": stdout_excerpt,
        "stderr_excerpt": stderr_excerpt,
        "stdout_truncated": stdout_truncated,
        "stderr_truncated": stderr_truncated,
    }


def default_output(tool_id: str) -> Path:
    return Path(f"review-tool-{tool_id}.json")


def collect_results(
    manifest: dict[str, Any] | Manifest,
    tool_id: str,
    raw_commands: list[str],
    *,
    not_run_reason: str | None = None,
    not_applicable_reason: str | None = None,
    run: Callable[[list[str], str, int], CommandResult] = run_command,
) -> dict[str, Any]:
    """Build one tool result with an injected command runner; no artifact writes.

    Validate the complete command list before executing the first command.
    """
    if not_run_reason or not_applicable_reason:
        if raw_commands:
            raise ValueError("applicability reason cannot be combined with --command")
        if not_run_reason and not_applicable_reason:
            raise ValueError("choose NOT_RUN or NOT_APPLICABLE, not both")
        result = {
            **identity(manifest),
            "tool_id": tool_id,
            "status": "NOT_RUN" if not_run_reason else "NOT_APPLICABLE",
            "reason": not_run_reason or not_applicable_reason,
            "commands": [],
        }
    else:
        if not raw_commands:
            raise ValueError(
                "at least one --command, --not-run-reason, or --not-applicable-reason required"
            )
        parsed = [parse_command(raw) for raw in raw_commands]
        try:
            commands = [COMMAND_RESULT.validate_python(run(*command)) for command in parsed]
        except ValidationError as exc:
            raise ValueError(
                validation_message("Invalid review command result", exc, COMMAND_RESULT)
            ) from None
        for (argv, cwd, timeout), command in zip(parsed, commands, strict=True):
            if (command["argv"], command.get("cwd", "."), command.get("timeout_seconds", 600)) != (
                argv,
                cwd,
                timeout,
            ):
                raise ValueError("Invalid review command result: command differs from request")
        status, invalid = command_outcome(commands)
        if invalid:
            index, message = invalid[0]
            raise ValueError(f"Invalid review command result [{index}]: {message}")
        result = {
            **identity(manifest),
            "tool_id": tool_id,
            "status": status,
            "reason": None,
            "commands": commands,
        }
    try:
        return dict(TOOL_RESULT.validate_python(result))
    except ValidationError as exc:
        raise ValueError(
            validation_message("Invalid review tool result", exc, TOOL_RESULT)
        ) from None


def main() -> int:
    return run(parse_args())


def run(args: argparse.Namespace) -> int:
    try:
        manifest = load_manifest(args.manifest)
        from factory.review.protocol.plan import validate_plan

        validate_plan(manifest)
        check = next((c for c in manifest["checks"] if c["id"] == args.tool_id), None)
        if check is None:
            raise ValueError("check not in pinned plan")
        if args.not_run_reason or args.not_applicable_reason:
            raise ValueError("planned check cannot be waived")
        if args.command:
            if check["execution"].get("stages"):
                raise ValueError("composite checks use the pinned stage declarations")
            planned = {k: check["execution"][k] for k in ("argv", "cwd", "timeout_seconds")}
            if [parse_command(raw) for raw in args.command] != [parse_command(json.dumps(planned))]:
                raise ValueError("command differs from pinned plan")
        from factory.database.provider import current_database
        from factory.review import review_run

        root = Path.cwd()
        run_id = review_run.identifier(manifest["review_id"])
        run = current_database().processes.get(root, run_id)
        if run.subject["manifest"] != manifest:
            raise ValueError("manifest differs from the persisted Review subject")
        request = "review-checks:" + graph_identity([manifest["snapshot_id"], args.tool_id])
        result = review_run.check(run_id, args.tool_id, request)
        output = args.output or args.manifest.parent / default_output(args.tool_id)
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(
            json.dumps(result, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        print(json.dumps(result, ensure_ascii=False))
        return 2 if result["status"] == "BLOCKED" else 1 if result["status"] == "FAIL" else 0
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        if getattr(args, "json", False):
            emit_error("review_checks", str(exc))
        else:
            print(f"ERROR: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
