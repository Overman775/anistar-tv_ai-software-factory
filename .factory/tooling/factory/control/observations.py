"""Persist source facts and expose read-only ordered projections."""

import time
from collections.abc import Generator
from typing import Protocol

from factory.contracts.runs import CallContext, RunAddress, RunEvent, RunUpdate
from factory.isolated_runs.contracts import Run
from factory.runtime.workflow_core import require


class ObservationRepository(Protocol):
    def project_id(self, *, create: bool = False) -> str | None: ...
    def get(self, run_id: str) -> Run: ...
    def publish_fact(self, run_id: str, update: RunUpdate) -> str: ...
    def read_facts(self, run_id: str, after: str | None) -> list[tuple[str, RunUpdate]]: ...


class Observations:
    def __init__(self, repository: ObservationRepository):
        self.registry = repository

    def authorize(self, context: CallContext, address: RunAddress, action: str) -> None:
        require(
            action in context.actions and context.factory_id == address.factory_id,
            "Access denied",
        )
        require(self.registry.project_id() == address.factory_id, "Access denied")
        self.registry.get(address.run_id)

    def get(self, context: CallContext, address: RunAddress) -> dict[str, object]:
        self.authorize(context, address, "read")
        return self.registry.get(address.run_id).public(detail=True)

    def publish(self, context: CallContext, address: RunAddress, update: RunUpdate) -> RunEvent:
        self.authorize(context, address, "publish")
        cursor = self.registry.publish_fact(address.run_id, update)
        return RunEvent(address=address, cursor=cursor, **update.model_dump())

    def events(
        self, context: CallContext, address: RunAddress, after: str | None = None
    ) -> list[RunEvent]:
        self.authorize(context, address, "read")
        rows = self.registry.read_facts(address.run_id, after)
        return [
            RunEvent(address=address, cursor=cursor, **update.model_dump())
            for cursor, update in rows
        ]

    def watch(
        self, context: CallContext, address: RunAddress, after: str | None = None
    ) -> Generator[RunEvent]:
        cursor = after
        while True:
            rows = self.events(context, address, cursor)
            for row in rows:
                cursor = row.cursor
                yield row
            if self.registry.get(address.run_id).finished_at is not None:
                # Re-read after observing termination so the final committed event is included.
                remaining = self.events(context, address, cursor)
                yield from remaining
                return
            time.sleep(0.25)
