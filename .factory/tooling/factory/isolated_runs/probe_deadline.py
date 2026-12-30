"""One absolute deadline for the external operations of each live request."""

import subprocess
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar

RESOURCE_VALIDITY = 4.0
_deadline: ContextVar[float | None] = ContextVar("live_status_deadline", default=None)


@contextmanager
def probe_deadline(deadline: float) -> Iterator[None]:
    token = _deadline.set(deadline)
    try:
        yield
    finally:
        _deadline.reset(token)


def bounded_call[T](seconds: float, action: Callable[[], T]) -> T:
    with probe_deadline(time.monotonic() + seconds):
        try:
            return action()
        except subprocess.TimeoutExpired:
            raise TimeoutError("Runtime operation deadline expired") from None


def time_left(default: float | None = None) -> float | None:
    deadline = _deadline.get()
    if deadline is None:
        return default
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("Live status deadline expired")
    return remaining if default is None else min(default, remaining)
