"""Immutable all-of dependencies shared by planning, gates and workflow checkpoints."""

from __future__ import annotations

from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass
from functools import lru_cache
from graphlib import TopologicalSorter
from types import MappingProxyType

type Visit = Callable[[str, frozenset[str]], None]
type Edges = tuple[tuple[str, tuple[str, ...]], ...]


@dataclass(frozen=True, eq=False)
class DependencyGraph:
    parents: Mapping[str, tuple[str, ...]]
    layers: tuple[tuple[str, ...], ...]

    def run(self, visit: Visit) -> None:
        for layer in self.layers:
            for key in layer:
                visit(key, frozenset(self.parents[key]))

    def ancestors(self, key: str) -> frozenset[str]:
        """Inspect only the compiled incoming dependencies reachable from this vertex."""
        seen = set(self.parents[key])
        pending = list(seen)
        while pending:
            for parent in self.parents[pending.pop()]:
                if parent not in seen:
                    seen.add(parent)
                    pending.append(parent)
        return frozenset(seen)

    def affected_by(self, roots: set[str]) -> set[str]:
        """Include the selected nodes and all work that depends on them."""
        affected = set(roots)
        if affected:
            for layer in self.layers:
                for key in layer:
                    if not affected.isdisjoint(self.parents[key]):
                        affected.add(key)
        return affected

    def ready(self, completed: frozenset[str]) -> frozenset[str]:
        return frozenset(
            key
            for key, deps in self.parents.items()
            if key not in completed and completed.issuperset(deps)
        )


def compile_dependencies(dependencies: Mapping[str, Collection[str]]) -> DependencyGraph:
    edges = tuple((key, tuple(dict.fromkeys(parents))) for key, parents in dependencies.items())
    return _compile(edges)


@lru_cache(maxsize=128)
def _compile(edges: Edges) -> DependencyGraph:
    parents = dict(edges)
    if any(dep not in parents for deps in parents.values() for dep in deps):
        raise ValueError("Unknown node dependency")
    order = {key: i for i, key in enumerate(parents)}
    sorter = TopologicalSorter(parents)
    sorter.prepare()
    layers = []
    while sorter.is_active():
        # Forward references can register a vertex in graphlib before its own declaration.
        layer = tuple(sorted(sorter.get_ready(), key=order.__getitem__))
        layers.append(layer)
        sorter.done(*layer)
    return DependencyGraph(MappingProxyType(parents), tuple(layers))
