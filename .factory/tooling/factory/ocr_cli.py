"""Install skill's CLI entry points for project-local OCR."""

import argparse
import sys
from pathlib import Path

from factory.cli_output import LAUNCHER, emit_error, emit_json
from factory.ocr import (
    OcrError,
    diagnose_ocr,
    expected_ocr,
    install_ocr,
    pending_action,
)


def build_install_parser(parser: argparse.ArgumentParser) -> argparse.ArgumentParser:
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Show whether the pinned binary would be reused or downloaded.",
    )
    return parser


def build_diagnose_parser(parser: argparse.ArgumentParser) -> argparse.ArgumentParser:
    return parser


def run(args: argparse.Namespace, *, install: bool) -> int:
    project_root = Path(__file__).resolve().parents[3]
    result: str
    try:
        if not install:
            installation, result = diagnose_ocr(project_root), "ready"
        elif args.dry_run:
            installation = expected_ocr(project_root)
            result = pending_action(installation)
        else:
            installation, result = install_ocr(project_root)
    except OcrError as error:
        if args.json:
            emit_error(error.code, str(error), next_action=f"See `{LAUNCHER} ocr install --help`.")
        else:
            print(f"BLOCKED: {error}", file=sys.stderr)
        return 1

    receipt = {
        "result": result,
        "path": str(installation.path),
        "version": installation.version,
        "commit": installation.commit,
        "platform": installation.platform,
        "sha256": installation.sha256,
        "schema_version": installation.schema_version,
    }
    if args.json:
        emit_json(receipt)
    else:
        for field, value in receipt.items():
            print(f"{field}: {value}")
    return 0
