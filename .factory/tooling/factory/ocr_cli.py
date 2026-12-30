"""Existing OCR CLI spelling, backed by the shared integration installer."""

import argparse
import sys

from factory.cli_output import LAUNCHER, emit_error, emit_json
from factory.integrations.cli import REJECTED_STATUSES, component_result
from factory.integrations.ocr import BACKEND
from factory.paths import FACTORY_ROOT
from factory.project.profile_io import bound_project_locations


def build_install_parser(parser: argparse.ArgumentParser) -> argparse.ArgumentParser:
    parser.add_argument("--dry-run", action="store_true", help="Preview the pinned installation.")
    return parser


def build_diagnose_parser(parser: argparse.ArgumentParser) -> argparse.ArgumentParser:
    return parser


def run(args: argparse.Namespace, *, install: bool) -> int:
    bound = bound_project_locations()
    row = component_result(
        bound.workspace.root.directory if bound else FACTORY_ROOT.parent,
        "ocr",
        BACKEND,
        "install" if install else "diagnose",
        None,
        None,
        install and args.dry_run,
    )
    status = row.pop("status")
    if status in REJECTED_STATUSES:
        error = row.get("reason", "The card and the local copy require reconciliation.")
        action = row.get("next_action", f"See `{LAUNCHER} integrations install ocr --help`.")
        if args.json:
            emit_error(row.get("code", "ocr_installation"), error, next_action=action)
        else:
            print(f"BLOCKED: {error} {action}", file=sys.stderr)
        return 1
    receipt = {key: value for key, value in row.items() if key not in {"id", "installed", "pinned"}}
    receipt["result"] = status
    if args.json:
        emit_json(receipt)
    else:
        for field, value in receipt.items():
            print(f"{field}: {value}")
    return 0
