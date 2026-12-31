"""Project the actual all-of dependencies into Mermaid without scheduling any task."""

from collections import Counter

from factory.dependency_graph import DependencyGraph


def mermaid_label(key: str) -> str:
    return "".join(
        char if char.isalnum() or char in " _-." else f"#{ord(char)};"
        for char in " ".join(key.splitlines())
    )


def render_dependencies(graph: DependencyGraph) -> str:
    lines = ["stateDiagram-v2", "  direction LR"]
    if not graph.parents:
        return "\n".join([*lines, "  [*] --> [*]"])
    consumers = Counter(p for deps in graph.parents.values() for p in deps)
    roots = sum(not deps for deps in graph.parents.values())
    leaves = len(graph.parents) - len(consumers)
    start = "outer_fork" if roots > 1 else "[*]"
    end = "complete" if leaves > 1 else "[*]"
    if roots > 1:
        lines.extend(["  state outer_fork <<fork>>", "  [*] --> outer_fork"])
    if leaves > 1:
        lines.extend(["  state complete <<join>>", "  complete --> [*]"])

    # Split/merge at each endpoint independently. Crossing branches need no nesting.
    sources = {}
    targets = {}
    for i, (key, deps) in enumerate(graph.parents.items()):
        name = f"node_{i}"
        lines.append(f"  {name}: {mermaid_label(key)}")
        sources[key] = targets[key] = name
        if consumers[key] > 1:
            sources[key] = f"fork_{i}"
            lines.extend([f"  state fork_{i} <<fork>>", f"  {name} --> fork_{i}"])
        if len(deps) > 1:
            targets[key] = f"join_{i}"
            lines.extend([f"  state join_{i} <<join>>", f"  join_{i} --> {name}"])

    for key, deps in graph.parents.items():
        if not deps:
            lines.append(f"  {start} --> {targets[key]}")
        for parent in deps:
            lines.append(f"  {sources[parent]} --> {targets[key]}")
        if not consumers[key]:
            lines.append(f"  {sources[key]} --> {end}")
    return "\n".join(lines)
