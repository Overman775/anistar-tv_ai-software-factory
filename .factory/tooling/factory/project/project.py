#!/usr/bin/env python3
"""Inspect project obligations without invoking agents or project commands."""

from __future__ import annotations

import argparse
import json
import re
import subprocess
from collections.abc import Callable
from contextlib import nullcontext
from pathlib import Path, PurePosixPath

from factory import file_reader
from factory.git_environment import checkout_environment
from factory.logging_config import diagnostic_operation
from factory.paths import FACTORY_ROOT
from factory.project.contracts import (
    AcceptedDocument,
    Snapshot,
)
from factory.project.profile_io import (
    compose_profile,
    configured_policy,
    load_profile,
    material_entries,
    review_materials,
    selected_config_project,
    sha,
    snapshot,
    validate_snapshot,
)
from factory.project.profile_io import (
    configured_profile as configured_profile,
)
from factory.project.profile_rules import (
    PROCESSES,
    document_paths,
    local_policy_files,
    project_checks,
    relative,
    require,
    required_checks,
    review_criteria,
    select_rules,
)


def normalize_review_revision_argument(revision: str) -> str:
    revision = revision.lower()
    require(
        re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", revision) is not None,
        "full baseline commit SHA required",
    )
    return revision


def review_snapshot(
    workspace: str | Path,
    revision: str,
    profile_path: str | Path | None = None,
    *,
    permits: Callable[[str], bool] | None = None,
) -> Snapshot:
    """Read the accepted project revision and its explicitly bound factory installation."""
    from factory.isolated_runs.binding import overlay_path
    from factory.review.path_policy import disk_reader
    from factory.review.review_policy import installed_profile, project_reader, verified_overlay

    env = checkout_environment()
    workspace = Path(workspace).absolute()
    selected_project = selected_config_project(workspace)
    supplied = profile_path.as_posix() if isinstance(profile_path, Path) else profile_path
    profile_path = relative(
        installed_profile(workspace, supplied) or ".factory/project/project.yaml"
    )
    git_root = Path(
        subprocess.run(
            ["git", "-C", str(workspace), "rev-parse", "--show-toplevel"],
            check=True,
            env=env,
            capture_output=True,
            text=True,
        ).stdout.removesuffix("\n")
    ).resolve()
    object_format = subprocess.run(
        ["git", "-C", str(git_root), "rev-parse", "--show-object-format=storage"],
        check=True,
        env=env,
        capture_output=True,
        text=True,
    ).stdout.strip()
    length = {"sha1": 40, "sha256": 64}.get(object_format)
    require(
        length is not None
        and isinstance(revision, str)
        and re.fullmatch(r"[0-9a-fA-F]{" + str(length) + r"}", revision) is not None,
        "full baseline commit SHA required",
    )
    revision = revision.lower()
    object_type = subprocess.run(
        ["git", "--no-replace-objects", "-C", str(git_root), "cat-file", "-t", revision],
        check=True,
        env=env,
        capture_output=True,
        text=True,
    ).stdout.strip()
    require(object_type == "commit", "full baseline commit SHA required")
    anchor = next(
        (
            parent
            for parent in reversed((workspace, *workspace.parents))
            if not parent.is_symlink() and parent.samefile(git_root)
        ),
        None,
    )
    require(anchor is not None, "workspace is outside the Git root")
    assert anchor is not None
    workspace_prefix = workspace.relative_to(anchor)
    accepted = project_reader(workspace, revision) if selected_project is not None else None
    overlay = selected_project is None and verified_overlay(workspace)
    installed = disk_reader(workspace)
    verified_directories: set[str] = set()

    def read(file: Path) -> bytes:
        selected = file.relative_to(workspace).as_posix()
        if accepted is not None:
            material = accepted(selected)
            require(material is not None, f"Missing accepted project policy: {selected}")
            assert material is not None
            return material
        if overlay and overlay_path(selected):
            material = installed(selected)
            require(material is not None, f"Missing accepted installation policy: {selected}")
            assert material is not None
            return material
        parts: list[str] = []
        # Check traversed components before normalizing .., including workspace aliases.
        for component in (*workspace_prefix.parts, *file.relative_to(workspace).parts):
            if component == "..":
                require(parts, "workspace is outside the Git root")
                parts.pop()
                continue
            parts.append(component)
            part = "/".join(parts)
            if part in verified_directories:
                continue
            mode = subprocess.run(
                [
                    "git",
                    "--no-replace-objects",
                    "-C",
                    str(git_root),
                    "ls-tree",
                    revision,
                    "--",
                    ":(literal)" + part,
                ],
                check=True,
                env=env,
                capture_output=True,
            ).stdout
            require(
                mode and not mode.startswith(b"120000"), f"missing/symlink baseline policy: {part}"
            )
            if mode.startswith(b"040000 tree "):
                verified_directories.add(part)
        rel = "/".join(parts)
        return subprocess.run(
            ["git", "--no-replace-objects", "-C", str(git_root), "show", f"{revision}:{rel}"],
            check=True,
            env=env,
            capture_output=True,
        ).stdout

    # load_profile normally checks local files. Materialize only the selected
    # trusted policy into a temporary bundle, preserving relative provenance.
    import tempfile

    prefix = PurePosixPath(profile_path).parent
    if permits is not None:
        require(permits(profile_path), "Review policy excludes its accepted project manifest")
    profile_raw = read(workspace / profile_path)
    definition_bytes = {}

    def read_definition(rel: str) -> bytes:
        path = (prefix / rel).as_posix()
        if permits is not None:
            require(permits(path), f"Review policy excludes an accepted definition: {path}")
        definition_bytes[rel] = read(workspace / path)
        return definition_bytes[rel]

    data, definition_paths = compose_profile(
        profile_raw, read_definition, connected=selected_project is not None
    )
    project_paths = {"AGENTS.md"}
    withheld = set()
    if (
        accepted is not None
        and (permits is None or permits("AGENTS.md"))
        and accepted("AGENTS.md") is None
    ):
        project_paths.remove("AGENTS.md")
        withheld.add("AGENTS.md")
    for audience, role in [("worker", "reviewer"), ("coordinator", None)]:
        for rule in select_rules(
            data, process="code-review", audience=audience, role=role, stage="review", scope=None
        ):
            if "file" not in rule:
                project_paths.update(document_paths(data, rule))
    documents: dict[str, AcceptedDocument] = {}
    for rel in sorted(project_paths):
        if permits is not None and not permits(rel):
            withheld.add(rel)
        else:
            raw = read(workspace / rel)
            documents[rel] = dict(content=raw.decode("utf-8"), sha256=sha(raw))
    with tempfile.TemporaryDirectory(prefix="factory-policy-") as tmp:
        root = Path(tmp)
        target = root / profile_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(profile_raw)
        local_paths = definition_paths + local_policy_files(
            data, Path(profile_path).parent.as_posix()
        )
        omitted = set()
        for rel in local_paths:
            path = (prefix / rel).as_posix()
            if permits is not None and not permits(path):
                withheld.add(path)
                omitted.add(rel)
                continue
            dest = target.parent / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(
                definition_bytes[rel] if rel in definition_bytes else read(workspace / path)
            )
        return snapshot(
            load_profile(
                target,
                workspace_root=root,
                omit_local_files=omitted,
                method_root=selected_project[0].method if selected_project else FACTORY_ROOT,
            ),
            source="git:" + revision,
            documents=documents,
            withheld_materials=withheld,
        )


def build_parser(
    parser: argparse.ArgumentParser | None = None,
) -> argparse.ArgumentParser:
    parser = parser or argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", default=".factory/factory.yaml")
    parser.add_argument("--workspace", default=".")
    sub = parser.add_subparsers(dest="action", required=True)
    from factory.project.initialize import arguments

    arguments(sub.add_parser("init", help="Review and attach an installed Local project"))
    discover = sub.add_parser("skill", help="Verify an installed integration discovery path")
    discover.add_argument("path", help="Absolute Graphify SKILL.md discovery path")
    explain = sub.add_parser("context", help="Resolve coordinator or worker project reading")
    explain.add_argument("--process", choices=sorted(PROCESSES), required=True)
    explain.add_argument("--audience", choices=["coordinator", "worker"], required=True)
    explain.add_argument("--role")
    explain.add_argument("--stage")
    explain.add_argument(
        "--policy-snapshot", help="Required accepted policy JSON for standalone review"
    )
    explain.add_argument(
        "--scope", action="append", help="Repeat exact project-relative path; absent means unknown"
    )
    checks = sub.add_parser("checks", help="Resolve mandatory Implement checks from a task JSON")
    checks.add_argument("task")
    checks.add_argument("--final", action="store_true")
    review = sub.add_parser(
        "review-policy", help="Capture accepted baseline policy before candidate review"
    )
    review.add_argument("--revision", required=True)
    review.add_argument("--profile-path")
    return parser


def _accepted_review_policy(workspace: Path, revision: str, profile: str | None) -> Snapshot:
    from factory.review.path_policy import load_policy
    from factory.review.review_policy import factory_reader, installed_profile, project_reader

    revision = normalize_review_revision_argument(revision)
    profile = installed_profile(workspace, profile) or ".factory/project/project.yaml"
    access = load_policy(
        factory_reader(workspace, FACTORY_ROOT, revision),
        project_reader(workspace, revision),
        profile,
    )
    return review_snapshot(
        workspace,
        revision,
        profile,
        permits=lambda path: access.classify(path).role != "excluded",
    )


def run(args: argparse.Namespace, parser: argparse.ArgumentParser) -> None:
    result: object
    try:
        require(
            args.action not in {"init", "skill"},
            "Run this project command using the installed Factory launcher",
        )
        selected_project = selected_config_project(args.workspace)
        diagnostics = (
            diagnostic_operation(args.workspace, "project." + args.action)
            if selected_project is None
            else nullcontext()
        )
        with diagnostics:
            if args.action == "review-policy":
                result = _accepted_review_policy(
                    Path(args.workspace).resolve(), args.revision, args.profile_path
                )
            elif args.action == "context" and args.process == "code-review":
                require(
                    args.policy_snapshot,
                    "standalone review needs --policy-snapshot from accepted baseline",
                )
                pinned = json.loads(
                    file_reader.read_text(Path(args.policy_snapshot), encoding="utf-8")
                )
                data = validate_snapshot(pinned)
                if selected_project is not None:
                    source = pinned["source"]
                    require(source.startswith("git:"), "Installed Review needs accepted Git policy")
                    expected = _accepted_review_policy(
                        selected_project[1],
                        source.removeprefix("git:"),
                        (PurePosixPath(pinned["profile_root"]) / pinned["manifest"]).as_posix(),
                    )
                    require(pinned == expected, "Review policy differs from accepted Git revision")
                result = {
                    "project": data["id"],
                    "policy_hash": pinned["sha256"],
                    "scope_status": "unknown" if args.scope is None else "known",
                    "review_criteria": review_criteria(data, "code-review.complete"),
                    "gates": [
                        g for g in data.get("gates", []) if "code-review.complete" in g["at"]
                    ],
                    "instructions": review_materials(
                        pinned,
                        Path(args.config).absolute().parent,
                        Path(args.workspace).resolve(),
                        role=args.role,
                        stage=args.stage or "review",
                        scope=args.scope,
                        audience=args.audience,
                    ),
                }
            else:
                require(
                    args.action != "context" or not args.policy_snapshot,
                    "review snapshot only belongs to code-review",
                )
                policy = configured_policy(args.config, args.workspace)
                if args.action == "checks":
                    result = required_checks(
                        policy["data"],
                        json.loads(file_reader.read_text(Path(args.task), encoding="utf-8")),
                        final=args.final,
                    )
                else:
                    instructions = material_entries(
                        policy,
                        args.workspace,
                        process=args.process,
                        audience=args.audience,
                        role=args.role,
                        stage=args.stage,
                        scope=args.scope,
                    )
                    result = {
                        "project": policy["data"]["id"],
                        "policy_hash": policy["hash"],
                        "scope_status": "unknown" if args.scope is None else "known",
                        "gates": [
                            g
                            for g in policy["data"].get("gates", [])
                            if any(at.startswith(args.process + ".") for at in g["at"])
                        ],
                        "decisions": policy["data"].get("decisions", []),
                        "checks": project_checks(policy["data"], all_processes=False)
                        if args.process == "implement"
                        else [],
                        "review_criteria": review_criteria(policy["data"])
                        if args.process in {"code-review", "code-audit", "implement"}
                        else [],
                        "instructions": instructions,
                    }
            print(json.dumps(result, ensure_ascii=False, indent=2))
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        if getattr(args, "json", False) and isinstance(exc, (OSError, ValueError)):
            raise
        parser.exit(1, f"BLOCKED: {exc}\n")


def main() -> None:
    parser = build_parser()
    run(parser.parse_args(), parser)


if __name__ == "__main__":
    main()
