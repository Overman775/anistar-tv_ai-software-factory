"""Offers and type-safe routing primitives shared by standalone process graphs."""

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Never

from pydantic_graph import StepContext
from pydantic_graph.step import StepFunction

from factory.graphs.program import Operations
from factory.processes.records import Attempt, ProcessRun
from factory.runtime.workflow_core import Invalid, require


@dataclass(frozen=True)
class Offer:
    action: str
    role: str | None = None
    reason: str | None = None


def offer(action: str, role: str | None = None) -> StepFunction:
    async def execute(ctx: StepContext) -> Offer:
        return Offer(action, role)

    return execute


def reject(_: ProcessRun, reason: str) -> Never:
    raise Invalid(reason)


def register(
    phases: tuple[str, ...], decision: str, actions: Mapping[str, StepFunction]
) -> Operations:
    def at(phase: str) -> Callable[[ProcessRun], bool]:
        return lambda run: run.state.phase == phase

    return Operations(
        actions,
        {decision: {phase: at(phase) for phase in phases}},
        reject,
        inputs=dict.fromkeys([decision, *actions], ProcessRun),
    )


def active(run: ProcessRun, node: str, dispatch: str | None) -> Attempt:
    attempts = run.state.attempts.get(node, [])
    require(
        attempts and dispatch and attempts[-1].dispatch == dispatch,
        "Wrong process assignment ticket",
    )
    return attempts[-1]
