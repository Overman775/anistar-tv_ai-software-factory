"""Drive a bound worker operation without turning missing evidence into success."""

from __future__ import annotations

import time
from collections.abc import Callable
from contextlib import AbstractContextManager
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from factory.runtime.implement_runtime import AttemptAddress


def await_attempt[T](
    address: AttemptAddress,
    *,
    observe: Callable[[AttemptAddress, bool], T | None],
    stopped: Callable[[], bool],
    request_stop: Callable[[AttemptAddress], None],
    interval: float,
    exited: Callable[[], bool] | None = None,
) -> T | None:
    """Observe this address until its adapter returns evidence or the launcher exits."""
    stop_sent = False
    while True:
        if not stop_sent and stopped():
            request_stop(address)
            stop_sent = True
        result = observe(address, stop_sent)
        if result is not None:
            return result
        if exited is not None and exited():
            # An exit only ends the wait. The adapter still needs its receipt.
            return observe(address, stop_sent)
        time.sleep(interval)


def run_attempt[L, T](
    *,
    ingress: AbstractContextManager[None],
    start: Callable[[], L],
    observe: Callable[[L], T],
) -> T:
    """Keep the assignment ingress open for exactly the launched operation."""
    with ingress:
        return observe(start())
