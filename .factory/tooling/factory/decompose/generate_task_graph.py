"""Validate the staged task graph and write the requested dependency view."""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path
from typing import TypedDict

from factory.cli_output import emit_error, emit_json
from factory.decompose.contracts import LoadResult
from factory.decompose.graph.relations import (
    check_circular_dependencies,
    check_deferred_cycles,
    check_mixed_relation_cycles,
    check_parent_task_cycles,
)
from factory.decompose.graph.render import (
    Violations,
    _ensure_directory,
    _write_violations_json,
    render_view,
)
from factory.decompose.graph.task_data import _graph_scope, load_source_lock, load_tasks
from factory.decompose.graph.validation import (
    validate_dependencies,
    validate_envelopes,
    validate_markdown_files,
)
from factory.decompose.staging.files import reject_symlink_ancestors
from factory.decompose.staging.output_safety import (
    atomic_write_text,
    guard_output,
    protected_inputs,
)
from factory.gates.gate_contract import GateResult, GateStatus
from factory.paths import FACTORY_ROOT
from factory.project.profile_io import configured_policy
from factory.project.skill_gates import check_decomposition_gates


class GraphResult(TypedDict):
    status: GateStatus
    graph: str | None
    task_count: int
    scope_count: int
    diagnostics: Violations | None
    project_gates: list[GateResult]


def build_parser(
    parser: argparse.ArgumentParser | None = None,
) -> argparse.ArgumentParser:
    parser = parser or argparse.ArgumentParser(
        description="Validate task JSON and build a Mermaid-dependency graph."
    )
    parser.add_argument("--config", default=str(FACTORY_ROOT / "factory.yaml"))
    parser.add_argument("--workspace", type=Path)
    parser.add_argument(
        "--staging-dir",
        default=".factory/memory/staging/tasks",
        help="Directory containing prepared tasks.",
    )
    parser.add_argument(
        "--output",
        default=".factory/memory/staging/mermaid_graph.txt",
        help="File for the Mermaid-block.",
    )
    parser.add_argument(
        "--source-lock",
        default=".factory/memory/staging/decomposition-source.json",
        help="Locked decomposition source.",
    )
    parser.add_argument(
        "--view",
        choices=("scope", "pydantic"),
        default="scope",
        help="Render scoped task relations or all execution dependencies with parallel branches",
    )
    parser.add_argument(
        "--core-only",
        action="store_true",
        help="Core preflight only; never authorizes final assembly",
    )
    return parser


def parse_args() -> argparse.Namespace:
    return build_parser().parse_args()


def run(args: argparse.Namespace) -> int:
    as_json = getattr(args, "json", False)
    try:
        result = write_graph(
            load_tasks(args.staging_dir),
            config=args.config,
            workspace=args.workspace,
            staging_dir=args.staging_dir,
            lock_path=args.source_lock,
            output=args.output,
            core_only=args.core_only,
            view=args.view,
        )
    except (OSError, ValueError) as exc:
        if as_json:
            emit_error("decompose_graph", str(exc))
        else:
            print(f"BLOCKED: {exc}", file=sys.stderr)
        return 2
    print(
        f"Tasks loaded: {result['task_count']}; scopes: {result['scope_count']}.", file=sys.stderr
    )
    report_gate(result["status"], result["diagnostics"], result["graph"])
    if as_json:
        emit_json(result)
    return {"PASS": 0, "FAIL": 1, "BLOCKED": 2}[result["status"]]


def report_gate(
    status: GateStatus, diagnostics: Violations | None, graph: str | None = None
) -> None:
    """Only a completed operation may announce a gate result or a public file."""
    if diagnostics:
        for cycles, label in (
            (diagnostics["cycles"], "Task dependency cycle"),
            (diagnostics["parent_task_cycles"], "Branch stack cycle (parent_task)"),
            (diagnostics["deferred_cycles"], "Deferred behavior cycle"),
            (diagnostics["mixed_relation_cycles"], "Mixed cycle"),
        ):
            for cycle in cycles:
                print(f"  {label}: {cycle}", file=sys.stderr)
        for message in diagnostics["violations"]:
            print(f"  - {message}", file=sys.stderr)
    summary = f"Graph gate: {status}."
    if graph is not None:
        summary += f" Graph written to {graph}."
    elif status != "PASS":
        summary += " Graph and final assembly blocked."
    print(summary, file=sys.stderr)


def write_graph(
    loaded: LoadResult,
    *,
    config: str | Path,
    workspace: str | Path | None,
    staging_dir: str | Path,
    lock_path: str | Path,
    output: str,
    core_only: bool,
    view: str,
) -> GraphResult:
    policy = configured_policy(config, workspace)
    reject_symlink_ancestors(Path(lock_path))
    source_lock, source_lock_violations = load_source_lock(lock_path)
    output_dir = os.path.dirname(output)
    protected = protected_inputs(config, staging_dir, lock_path, policy, source_lock)
    output_path = Path(output)
    outputs = [
        output_path,
        Path(output_dir or ".") / "violations.json",
        Path(output_dir or ".") / "dependency_violations.md",
        Path(output_dir or ".") / "decomposition-gates.json",
    ]
    if len({p.resolve() for p in outputs}) != len(outputs):
        raise ValueError("Graph and diagnostics must use distinct paths")
    for candidate in outputs:
        guard_output(candidate, protected)
        if candidate.is_symlink() or (candidate.is_file() and candidate.stat().st_nlink != 1):
            raise ValueError("Graph output must not use a symlink or hardlink")
    tasks, envelopes, load_violations = loaded["tasks"], loaded["envelopes"], loaded["errors"]

    if source_lock is not None and source_lock.get("project_policy_sha256") != policy["hash"]:
        source_lock_violations.append(
            "SOURCE_DRIFT: project policy changed or baseline missing. Re-intake required."
        )

    scope_count = len({_graph_scope(task) for task in tasks.values()})

    messages = (
        load_violations
        + source_lock_violations
        + validate_dependencies(tasks)
        + validate_envelopes(envelopes, tasks, source_lock)
        + validate_markdown_files(tasks, envelopes)
    )
    dependency_cycles = check_circular_dependencies(tasks)
    parent_task_cycles = check_parent_task_cycles(tasks)
    deferred_cycles = check_deferred_cycles(tasks)
    mixed_relation_cycles = check_mixed_relation_cycles(tasks)
    has_cycles = bool(
        dependency_cycles or parent_task_cycles or deferred_cycles or mixed_relation_cycles
    )
    source_drift = any("SOURCE_DRIFT:" in message for message in source_lock_violations)
    status: GateStatus = "BLOCKED" if source_drift else "FAIL" if messages or has_cycles else "PASS"
    gates: list[GateResult] = []
    if status == "PASS" and not core_only:
        gates = check_decomposition_gates(
            policy, tasks, envelopes, staging_dir, lock_path, output_dir or "."
        )
        checks = [
            (gate, check) for gate in gates for check in gate["checks"] if check["status"] != "PASS"
        ]
        statuses = {check["status"] for _, check in checks}
        status = "FAIL" if "FAIL" in statuses else "BLOCKED" if statuses else "PASS"
        messages.extend(
            f"{gate['gate_id']}: {check['id']}: {check['status']}: {check['message']}"
            for gate, check in checks
        )
    elif status == "FAIL" and not core_only:
        messages.append("Core validation must pass before project commands")
    result: GraphResult = {
        "status": status,
        "graph": None,
        "task_count": len(tasks),
        "scope_count": scope_count,
        "diagnostics": None,
        "project_gates": gates,
    }
    if messages or has_cycles:
        result["diagnostics"] = _write_violations_json(
            output_dir,
            messages,
            dependency_cycles,
            parent_task_cycles,
            deferred_cycles,
            mixed_relation_cycles,
        )
        violations_md_file = os.path.join(output_dir, "dependency_violations.md")
        _ensure_directory(output_dir)
        lines = ["# Decomposition violations\n\n"]
        lines.extend(f"- {message}\n" for message in messages)
        lines.extend(f"- 🚨 Cycle depends_on: {cycle}\n" for cycle in dependency_cycles)
        lines.extend(f"- 🚨 Cycle parent_task: {cycle}\n" for cycle in parent_task_cycles)
        lines.extend(f"- 🚨 Cycle deferred: {cycle}\n" for cycle in deferred_cycles)
        lines.extend(f"- 🚨 Mixed cycle: {cycle}\n" for cycle in mixed_relation_cycles)
        atomic_write_text(violations_md_file, "".join(lines))
        if os.path.exists(output):
            os.remove(output)
        return result

    violations_file = os.path.join(output_dir, "violations.json")
    violations_md_file = os.path.join(output_dir, "dependency_violations.md")
    for stale_file in (violations_file, violations_md_file):
        if os.path.exists(stale_file):
            os.remove(stale_file)

    mermaid_block = render_view(tasks, view)
    _ensure_directory(output_dir)
    atomic_write_text(output, mermaid_block)
    result["graph"] = output
    return result


def main() -> None:
    sys.exit(run(parse_args()))


if __name__ == "__main__":
    main()
