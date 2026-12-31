"""Select one route through the sealed process definition, without scheduling workers."""

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any

from factory.graphs.definition import Action, Call, Node, Route, Selection, parse

type Predicates = Mapping[str, Callable[[Any], bool]]
type Handler = Callable[[Any, Any], object]


@dataclass(frozen=True)
class Operations:
    actions: Mapping[str, Handler]
    decisions: Mapping[str, Predicates]
    hold: Callable[[Any, str], object]
    record: Callable[[Any, Any, list[str]], None] | None = None
    inputs: Mapping[str, type | tuple[type, ...]] = field(default_factory=dict)


def choose(value: object, routes: list[Route], predicates: Predicates) -> tuple[str, str]:
    facts = {key for key, predicate in predicates.items() if predicate(value)}
    matches = [r for r in routes if r.outcome in facts and facts.issuperset(r.requires)]
    priority = max((r.priority for r in matches), default=None)
    winners = {r.target for r in matches if r.priority == priority}
    if len(winners) == 1:
        return winners.pop(), ""
    return (
        "",
        f"outcomes={sorted(facts)}, rules={[(r.outcome, r.priority, r.target) for r in routes]}, matched targets={sorted(winners)}",
    )


def check_operation(address: str, node: Node, operations: Operations) -> None:
    if isinstance(node, Action) and node.operation not in operations.actions:
        raise ValueError(f"{address}: unknown operation {node.operation}")
    if isinstance(node, Selection):
        known = operations.decisions.get(node.decision)
        if known is None:
            raise ValueError(f"{address}: unknown decision {node.decision}")
        declared = {r.outcome for r in node.routes}
        unknown = (declared | {k for r in node.routes for k in r.requires}) - known.keys()
        missing = known.keys() - declared
        if missing or unknown:
            raise ValueError(
                f"{address}: missing outcomes {sorted(missing)}, unknown {sorted(unknown)}"
            )


@dataclass(frozen=True)
class Step:
    node: Node
    after: str | None


def sibling(address: str, target: str) -> str:
    # A definition's names cannot contain slashes.
    return address.rpartition("/")[0] + "/" + target


@dataclass(frozen=True)
class Program:
    entry: str
    steps: Mapping[str, Step]
    operations: Operations

    def run(self, inputs: object, *, state: object = None) -> object:
        """Calls are already linked to their own continuation. Only decisions branch."""
        value = inputs
        path: list[str] = []
        visits: dict[str, int] = {}
        problem = ""
        cursor: str | None = self.entry
        while cursor is not None:
            address = cursor
            step = self.steps[address]
            node, cursor = step.node, step.after
            path.append(address)
            if isinstance(node, Action | Selection):
                key = node.operation if isinstance(node, Action) else node.decision
                expected = self.operations.inputs.get(key)
                if expected is not None and not isinstance(value, expected):
                    problem = f"{address}: {key} cannot consume {type(value).__name__}"
                    break
            if node.limit is not None:
                visits[address] = visits.get(address, 0) + 1
                if visits[address] > node.limit:
                    problem = f"{address}: visit limit {node.limit} exhausted"
                    break
            if isinstance(node, Action):
                value = self.operations.actions[node.operation](value, state)
            elif isinstance(node, Selection):
                target, reason = choose(
                    value, node.routes, self.operations.decisions[node.decision]
                )
                path[-1] = f"{address} -> {target or reason}"
                if reason:
                    problem = f"{address}: {reason}"
                    break
                cursor = sibling(address, target)
        if self.operations.record:
            self.operations.record(state, inputs, path)
        return self.operations.hold(inputs, problem) if problem else value

    def render(self, *, direction: str) -> str:
        """Render the same linked locations and call returns used by run()."""
        names = {address: f"s{i}" for i, address in enumerate(self.steps)}
        lines = ["stateDiagram-v2", f"  direction {direction}", f"  [*] --> {names[self.entry]}"]
        for address, step in self.steps.items():
            node = step.node
            source = names[address]
            if isinstance(node, Selection):
                label = f"decide {node.decision}"
            elif isinstance(node, Call):
                label = f"call {node.call}"
            else:
                label = node.operation
            limit = f" (limit {node.limit})" if node.limit else ""
            lines.append(f"  {source}: {address} / {label}{limit}")
            if isinstance(node, Selection):
                for rule in node.routes:
                    target = names[sibling(address, rule.target)]
                    condition = " + ".join([rule.outcome, *rule.requires])
                    lines.append(f"  {source} --> {target}: {condition} ({rule.priority})")
            else:
                dest = names[step.after] if step.after is not None else "[*]"
                lines.append(f"  {source} --> {dest}")
        return "\n".join(lines) + "\n"


def compile_program(name: str, documents: dict[str, str], operations: Operations) -> Program:
    definitions = {key: parse(key, text) for key, text in documents.items()}
    steps: dict[str, Step] = {}

    def link(graph: str, path: str, continuation: str | None, ancestors: tuple[str, ...]) -> str:
        if graph in ancestors:
            raise ValueError(f"{path}: recursive call to {graph}")
        if graph not in definitions:
            raise ValueError(f"{path}: missing definition {graph}")
        definition = definitions[graph]
        for key, node in definition.nodes.items():
            address = f"{path}/{key}"
            check_operation(address, node, operations)
            after = None
            if not isinstance(node, Selection):
                after = f"{path}/{node.after}" if node.after else continuation
                if isinstance(node, Call):
                    after = link(node.call, address, after, (*ancestors, graph))
            steps[address] = Step(node, after)
        return f"{path}/{definition.entry}"

    entry = link(name, name, None, ())
    return Program(entry, MappingProxyType(steps), operations)
