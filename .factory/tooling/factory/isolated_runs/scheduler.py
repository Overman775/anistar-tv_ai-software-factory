"""Admission rules for the controller's ordered queue."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from concurrent.futures import Future, ThreadPoolExecutor
from contextvars import copy_context
from dataclasses import dataclass

from factory.isolated_runs.contracts import WaitReason, WaitSpan
from factory.isolated_runs.hosts import HostCapacity


@dataclass(frozen=True)
class ServerState:
    capacity: HostCapacity = HostCapacity()
    draining: bool = False
    generation: int = 0


@dataclass(frozen=True)
class Reachability:
    reason: str | None = None
    manual: bool = False


def slot_reason(
    maximum: int, used: int, server: ServerState, occupied: int, name: str | None
) -> tuple[WaitReason, str] | None:
    if server.capacity.invalid:
        return "configuration", "Selected sandbox host has invalid capacity settings"
    if server.draining:
        return "maintenance", "Selected sandbox host is in maintenance"
    if used >= maximum:
        return "project_slot", f"Run slots in use: {used}/{maximum}"
    limit = server.capacity.maximum
    if limit is not None and occupied >= limit:
        return "host_slot", f"{name}: sandbox slots in use: {occupied}/{limit}"
    return None


def wait_totals(spans: Iterable[WaitSpan]) -> dict[str, dict[str, float | int | None]]:
    groups: dict[str, list[WaitSpan]] = {}
    for span in spans:
        groups.setdefault(span.reason, []).append(span)
    return {reason: _union(group) for reason, group in groups.items()}


def _union(spans: list[WaitSpan]) -> dict[str, float | int | None]:
    intervals = sorted(
        (span.began_at, span.ended_at)
        for span in spans
        if span.ended_at is not None and span.ended_at >= span.began_at
    )
    seconds = 0.0
    last = float("-inf")
    for start, end in intervals:
        seconds += max(0.0, end - max(start, last))
        last = max(last, end)
    return {
        "measured_seconds": seconds if intervals else None,
        "incomplete": len(spans) - len(intervals),
    }


class WorkSlots[K, V]:
    """Keep submissions within executor capacity, including completed callbacks."""

    def __init__(self, name: str, capacity: int) -> None:
        self._executor = ThreadPoolExecutor(max_workers=capacity, thread_name_prefix=name)
        self._capacity = capacity
        self._jobs: dict[K, Future[V]] = {}

    def __enter__(self) -> WorkSlots[K, V]:
        return self

    def __exit__(self, *_: object) -> None:
        self._executor.shutdown(cancel_futures=True)

    def occupied(self, key: K) -> bool:
        return key in self._jobs

    def available(self, key: K) -> bool:
        return key not in self._jobs and len(self._jobs) < self._capacity

    def start(self, key: K, operation: Callable[[], V]) -> bool:
        if not self.available(key):
            return False
        self._jobs[key] = self._executor.submit(copy_context().run, operation)
        return True

    def take(self, key: K) -> Future[V] | None:
        operation = self._jobs.get(key)
        if operation is not None and operation.done():
            return self._jobs.pop(key)
        return None
