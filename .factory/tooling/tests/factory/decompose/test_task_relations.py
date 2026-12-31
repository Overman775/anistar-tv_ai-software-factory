from __future__ import annotations

import sys

import pytest

from factory.decompose.contracts import LoadedTask
from factory.decompose.graph.relations import (
    TaskRelationGraph,
    build_relation_graph,
    check_circular_dependencies,
    check_mixed_relation_cycles,
    check_parent_task_cycles,
)
from factory.decompose.graph.render import generate_mermaid_graph, render_view
from factory.decompose.graph.validation import validate_dependencies
from factory.dependency_graph import compile_dependencies
from factory.graphs.dependency_diagram import render_dependencies

pytestmark = pytest.mark.level("unit")


def task(
    task_id: str,
    *,
    filename: str | None = None,
    scope: str = "orders",
    purpose: str = "functionality",
    depends_on: list[str] | None = None,
    parent_task: str | None = None,
    blocked_by: list[str] | None = None,
    deferred: list[dict[str, str]] | None = None,
) -> LoadedTask:
    # Normalization is covered by the staging tests in test_generate_task_graph.py.
    return {
        "id": task_id,
        "name": "Show orders",
        "filename": filename if filename is not None else f"{task_id[-2:]}-orders.md",
        "estimate": "6–8 h",
        "purpose": purpose,
        "scope": scope,
        "depends_on": depends_on,
        "parent_task": parent_task,
        "blocked_by": blocked_by,
        "deferred": deferred,
    }


def test_filename_and_sequence_validation() -> None:
    wrong = task("orders-01", filename="orders-01.md")
    legacy = task("orders-1", filename="1-orders.md")
    assert any("01-slug.md" in m for m in validate_dependencies({"orders-01": wrong}))
    assert any("-NN" in m for m in validate_dependencies({"orders-1": legacy}))


def test_parent_and_deferred_validation() -> None:
    first = task("orders-01", parent_task="orders-missing-00")
    assert any(
        "parent task" in m and "orders-missing-00" in m
        for m in validate_dependencies({"orders-01": first})
    )
    for closer, expected in (
        ("orders-missing-02", "missing closing task"),
        ("orders-01", "cannot be closed by the same task"),
        ("orders-02", None),
    ):
        first = task(
            "orders-01",
            deferred=[
                {
                    "behavior": "error_and_retry",
                    "completed_by": closer,
                    "temporary_behavior": "generic_error",
                }
            ],
        )
        tasks = {"orders-01": first, "orders-02": task("orders-02")}
        messages = validate_dependencies(tasks)
        if expected is None:
            assert messages == []
        else:
            assert any(expected in m and closer in m for m in messages)


def test_dependency_and_parent_cycles() -> None:
    tasks = {
        "orders-01": task("orders-01", depends_on=["orders-02"]),
        "orders-02": task("orders-02", depends_on=["orders-01"]),
    }
    assert check_circular_dependencies(tasks) == ["orders-01 -> orders-02 -> orders-01"]
    tasks = {
        "orders-01": task("orders-01", parent_task="orders-02"),
        "orders-02": task("orders-02", parent_task="orders-01"),
    }
    assert check_circular_dependencies(tasks) == []
    assert check_parent_task_cycles(tasks) == ["orders-01 -> orders-02 -> orders-01"]


def test_mixed_cycle_and_broken_edge() -> None:
    tasks = {
        "orders-01": task("orders-01", depends_on=["orders-02"]),
        "orders-02": task("orders-02", parent_task="orders-01"),
    }
    assert check_circular_dependencies(tasks) == []
    assert check_parent_task_cycles(tasks) == []
    assert check_mixed_relation_cycles(tasks) == ["orders-01 -> orders-02 -> orders-01"]
    tasks["orders-02"] = task("orders-02")
    assert check_mixed_relation_cycles(tasks) == []


def test_long_dependency_chain() -> None:
    depth = sys.getrecursionlimit() + 10
    tasks: dict[str, LoadedTask] = {
        str(i): task(str(i), depends_on=[str(i + 1)]) for i in range(depth)
    }
    tasks[str(depth)] = task(str(depth), depends_on=[str(depth - 1)])
    assert check_circular_dependencies(tasks) == [f"{depth - 1} -> {depth} -> {depth - 1}"]
    assert check_mixed_relation_cycles(tasks) == []
    assert TaskRelationGraph.for_relation(tasks, "depends_on").predecessors("0") == {
        str(i) for i in range(1, depth + 1)
    }


def test_execution_view_combines_only_internal_hard_dependencies() -> None:
    keys = ("parent-01", "producer-02", "review-03", "task-04")
    tasks = {key: task(key) for key in keys}
    tasks["task-04"] = task(
        "task-04",
        parent_task="parent-01",
        depends_on=["producer-02"],
        blocked_by=["review-03", "API access, including `sandbox`"],
    )
    expected = compile_dependencies(
        {
            "parent-01": [],
            "producer-02": [],
            "review-03": [],
            "task-04": ["producer-02", "parent-01", "review-03"],
        }
    )
    assert (
        render_view(tasks, "pydantic") == "```mermaid\n" + render_dependencies(expected) + "\n```"
    )


def test_parent_and_blocker_edges() -> None:
    parent = task("orders-01")
    child = task("orders-02", parent_task="orders-01")
    tasks = {"orders-01": parent, "orders-02": child}
    assert 'task_000 -. "branch stack" .-> task_001' in generate_mermaid_graph(tasks)
    child["depends_on"] = ["orders-01"]
    assert build_relation_graph(tasks)["orders-02"] == [("orders-01", "depends_on")]
    graph = generate_mermaid_graph(tasks)
    assert graph.count("task_000 --> task_001") == 1
    assert "branch stack" not in graph
    child = task("orders-02", blocked_by=["orders-01"])
    tasks["orders-02"] = child
    assert build_relation_graph(tasks)["orders-02"] == [("orders-01", "blocked_by")]
    graph = generate_mermaid_graph(tasks)
    assert 'task_000 -. "blocks" .-> task_001' in graph
    assert "blocker_000" not in graph
    child["depends_on"] = ["orders-01"]
    assert build_relation_graph(tasks)["orders-02"] == [("orders-01", "depends_on")]
    graph = generate_mermaid_graph(tasks)
    assert graph.count("task_000 --> task_001") == 1
    assert "blocks" not in graph


def test_mermaid_purpose_classes() -> None:
    tasks = {
        "orders-01": task("orders-01"),
        "orders-02": task("orders-02", purpose="technical_preparation"),
        "orders-03": task("orders-03", purpose="research"),
    }
    graph = generate_mermaid_graph(tasks)
    assert [
        line.strip() for line in graph.splitlines() if line.strip().startswith("classDef ")
    ] == [
        "classDef functionality fill:#bbf,stroke:#333,stroke-width:1px;",
        "classDef technical_preparation fill:#6f9,stroke:#333,stroke-width:1px;",
        "classDef research fill:#f9f,stroke:#333,stroke-width:1px;",
        "classDef backend fill:#ff9,stroke:#333,stroke-width:1px,stroke-dasharray: 5 5;",
    ]
    assert "class task_000 functionality;" in graph
    assert "class task_001 technical_preparation;" in graph
    assert "class task_002 research;" in graph


def test_mermaid_safe_aliases_and_order() -> None:
    first = 'orders/list "core"-01'
    second = "z-orders-02"
    tasks = {
        first: task(first, scope='orders/list "scope"', blocked_by=['API/BLOCK "1"-x']),
        second: task(second, scope="other", depends_on=[first], blocked_by=["z-external"]),
    }
    reversed_tasks = dict(reversed(list(tasks.items())))
    assert list(tasks) != list(reversed_tasks)
    graph = generate_mermaid_graph(tasks)
    assert graph == generate_mermaid_graph(reversed_tasks)
    assert 'subgraph scope_000 ["Scope: orders/list &quot;scope&quot;"]' in graph
    assert 'subgraph scope_001 ["Scope: other"]' in graph
    assert 'task_000["orders/list &quot;core&quot;-01<br/>Show orders (6–8 h)"]' in graph
    assert 'blocker_000["Blocker: API/BLOCK &quot;1&quot;-x"]' in graph
    assert 'blocker_001["Blocker: z-external"]' in graph
    assert "task_000 --> task_001" in graph
    assert "blocker_000 -.-> task_000" in graph
    assert "blocker_001 -.-> task_001" in graph
