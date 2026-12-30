"""Check current project rule edits using accepted access policy and the real OCR adapter."""

from __future__ import annotations

import argparse
import subprocess
from pathlib import Path

from factory.cli_output import emit_error, emit_json
from factory.paths import FACTORY_ROOT
from factory.review.path_policy import disk_reader, load_policy
from factory.review.protocol.contracts import valid_scope_path
from factory.review.review_policy import (
    configured_project,
    factory_reader,
    git,
    installed_profile,
    map_locations,
    project_reader,
)
from factory.review.rule_package import accepted_ocr
from factory.review.rule_selection import LAYERS, FileSide, load_map, resolve


def build_parser(parser: argparse.ArgumentParser) -> argparse.ArgumentParser:
    parser.description = "Check current Review rule edits for an existing or future project path."
    parser.add_argument("action", choices=["check"], help="Resolve policies without a Review run")
    parser.add_argument("--path", required=True, help="Repository-relative source path")
    parser.add_argument("--show-text", choices=LAYERS, help="Return the exact text for one layer")
    return parser


def check(root: Path, path: str, show_text: str | None) -> tuple[dict[str, object], list[str]]:
    if not valid_scope_path(path) or path == "." or "\\" in path or "\0" in path:
        raise ValueError("Supply a repository-relative source path")
    revision = git(root, "rev-parse", "--verify", "HEAD^{commit}").decode().strip()
    factory = factory_reader(root, FACTORY_ROOT, revision)
    profile = installed_profile(root, None) or configured_project(factory)
    policy = load_policy(factory, project_reader(root, revision), profile)
    decision = policy.classify(path)
    if decision.role == "excluded":
        return {"role": decision.role, "reason": decision.reason, "calls": 0}, [decision.reason]

    project = disk_reader(root)
    content = project(path)
    factory_map, project_map = map_locations(profile)

    def project_instruction(path: str) -> bytes | None:
        if path != project_map and policy.classify(path).role == "excluded":
            raise ValueError(f"Review policy excludes instruction: {path}")
        return project(path)

    package = resolve(
        accepted_ocr(root),
        [FileSide(path, "new", content)],
        [
            ("ocr", lambda: load_map(factory, factory_map)),
            ("factory", lambda: load_map(factory, factory_map)),
            ("project", lambda: load_map(project_instruction, project_map)),
        ],
        allow_partial=True,
    )
    active = {match["layer"]: match for match in package["matches"]}
    failures = package["errors"]
    by_name = content is None
    rows = []
    heading = "⚠️ **Проверка неполная**"
    lines = [heading] if failures else []
    lines.append(f"Проба рабочей настройки: {path}" + (" (только по имени)" if by_name else ""))
    for layer in LAYERS:
        row = {"layer": layer}
        if layer in failures:
            row.update(status="error", reason=failures[layer])
        elif layer == "ocr" and by_name and path.lower().endswith(".m"):
            row.update(status="needs_file", reason="Для выбора этой инструкции нужен файл")
        elif match := active.get(layer):
            row.update(status="matched", pattern=match["pattern"], source=match["source"])
            if show_text == layer:
                row["text"] = package["texts"][match["text_sha256"]]
        else:
            row.update(
                status="unmatched" if layer in package["layers"] else "unchecked",
                reason="Нет совпадения" if layer in package["layers"] else "Слой не проверен",
            )
        rows.append(row)
        detail = f"{row['pattern']} · {row['source']}" if "pattern" in row else row["reason"]
        lines.append(f"{layer} · {detail}")
    if show_text is not None and (
        text := next(row.get("text") for row in rows if row["layer"] == show_text)
    ):
        lines.extend(["", text])
    return {
        "status": "INCOMPLETE" if failures else "COMPLETE",
        "heading": heading if failures else None,
        "probe": "working",
        "basis": "name" if by_name else "content",
        "path": path,
        "role": decision.role,
        "calls": package["calls"],
        "rules": rows,
    }, lines


def run(args: argparse.Namespace) -> int:
    try:
        root = Path(git(Path.cwd(), "rev-parse", "--show-toplevel").decode().rstrip("\n"))
        result, lines = check(root, args.path, args.show_text)
        if args.json:
            emit_json(result)
        else:
            print("\n".join(lines))
        return int(result.get("status") == "INCOMPLETE")
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        emit_error("review_rules", str(exc))
        return 1
