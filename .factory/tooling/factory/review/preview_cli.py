"""Explain Review scope without starting a run or selecting instructions."""

import argparse
import subprocess
from pathlib import Path
from typing import Any

from factory.cli_output import emit_error, emit_json
from factory.paths import FACTORY_ROOT
from factory.review import revision_selection, selection, subject
from factory.review.protocol.artifact_io import load_object
from factory.review.review_policy import git


def build_parser(parser: argparse.ArgumentParser) -> argparse.ArgumentParser:
    parser.add_argument("--input", type=Path, required=True, help="Review request JSON")
    return parser


def run(args: argparse.Namespace) -> int:
    try:
        root = Path(git(Path.cwd(), "rev-parse", "--show-toplevel").decode().rstrip("\n"))
        raw = load_object(args.input)
        captured: Any
        match raw.get("mode"):
            case "local":
                captured, _ = subject.capture_local(
                    root,
                    FACTORY_ROOT,
                    base=raw.get("base_sha"),
                    scope=raw.get("scope_files"),
                    profile=raw.get("project_profile"),
                )
            case "branch" | "pr":
                captured, _ = revision_selection.comparison(raw, root, FACTORY_ROOT)
            case "feature":
                captured, _ = revision_selection.feature(raw, root, FACTORY_ROOT)
            case _:
                raise ValueError("Choose local, feature, branch or pr")
        rows = captured["selection"]
        error = captured.get("selection_error")
        emit_json(
            {
                "status": "INCOMPLETE" if error else "COMPLETE",
                "reason": error,
                "operations": rows,
                **selection.counts(rows),
            }
        )
        return int(bool(error))
    except (ValueError, KeyError, OSError, subprocess.CalledProcessError) as exc:
        emit_error("review_preview", str(exc))
        return 1
