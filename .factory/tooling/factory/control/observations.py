"""Persist source facts and expose read-only ordered projections."""

import time
from collections.abc import Generator
from typing import Protocol

from factory.contracts.runs import CallContext, RunAddress, RunEvent, RunUpdate
from factory.isolated_runs.contracts import Run
from factory.runtime.workflow_core import require

WATCH_PAGE_SIZE = 1024


class ObservationRepository(Protocol):
    def control_run(self, address: RunAddress) -> Run: ...
    def publish_fact(self, run_id: str, update: RunUpdate) -> str: ...
    def read_facts(
        self, address: RunAddress, after: str | None, limit: int | None = None
    ) -> tuple[bool, list[tuple[str, RunUpdate]]]: ...


def require_access(context: CallContext, factory_id: str, action: str) -> None:
    require(action in context.actions and context.factory_id == factory_id, "Access denied")


def _event(address: RunAddress, cursor: str, update: RunUpdate) -> RunEvent:
    return RunEvent(
        address=address,
        cursor=cursor,
        source_id=update.source_id,
        kind=update.kind,
        data=update.data,
    )


class Observations:
    def __init__(self, repository: ObservationRepository):
        self.registry = repository

    def authorize(self, context: CallContext, address: RunAddress, action: str) -> Run:
        require_access(context, address.factory_id, action)
        return self.registry.control_run(address)

    def get(self, context: CallContext, address: RunAddress) -> dict[str, object]:
        return self.authorize(context, address, "read").public(detail=True)

    def publish(self, context: CallContext, address: RunAddress, update: RunUpdate) -> RunEvent:
        self.authorize(context, address, "publish")
        cursor = self.registry.publish_fact(address.run_id, update)
        return _event(address, cursor, update)

    def events(
        self, context: CallContext, address: RunAddress, after: str | None = None
    ) -> list[RunEvent]:
        require_access(context, address.factory_id, "read")
        _, rows = self.registry.read_facts(address, after)
        return [_event(address, cursor, update) for cursor, update in rows]

    def watch(
        self, context: CallContext, address: RunAddress, after: str | None = None
    ) -> Generator[RunEvent]:
        require_access(context, address.factory_id, "read")
        while True:
            finished, rows = self.registry.read_facts(address, after, WATCH_PAGE_SIZE)
            if not rows:
                if finished:
                    return
                time.sleep(0.25)
            for cursor, update in rows:
                yield _event(address, cursor, update)
                after = cursor
