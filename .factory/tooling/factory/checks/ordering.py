"""Project active stage dependencies onto independently runnable commands."""

from collections.abc import Mapping, Sequence


def command_dependencies(
    stages: Mapping[str, Sequence[str]],
    after: Mapping[str, Sequence[str]],
    *,
    test_modes: Mapping[str, str],
) -> dict[str, list[str]]:
    """A sibling can use an earlier stage. Outside the group, wait for the entire command."""
    owners: dict[str, str] = {}
    for root, parts in stages.items():
        for child in parts:
            if child == root or child not in stages or child in owners:
                raise ValueError("composite stages require distinct active command declarations")
            if stages[child]:
                raise ValueError("composite stage must be a direct command: " + child)
            if child in test_modes and test_modes[child] != "full":
                raise ValueError("Composite test stage requires full execution: " + child)
            owners[child] = root
        if parts and root in test_modes and not any(child in test_modes for child in parts):
            raise ValueError("Composite test command requires a physical test stage: " + root)

    dependencies: dict[str, list[str]] = {}
    for root, parts in stages.items():
        if root in owners:
            continue
        external: dict[str, None] = {}
        completed: set[str] = set()
        for current in (root, *parts):
            for prerequisite in after.get(current, ()):
                if prerequisite not in stages:
                    raise ValueError(f"Unknown check dependency for {current}: {prerequisite}")
                owner = owners.get(prerequisite, prerequisite)
                if owner != root:
                    external[owner] = None
                elif prerequisite not in completed:
                    raise ValueError(
                        f"Composite stage dependency out of order: {current} after {prerequisite}"
                    )
            if current != root:
                completed.add(current)
        dependencies[root] = list(external)
    return dependencies
