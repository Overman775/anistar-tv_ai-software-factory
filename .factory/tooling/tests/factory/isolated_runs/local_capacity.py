"""Limit only tests that explicitly need installed Local capacity."""

import os
import time
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager

import pytest


@contextmanager
def _slots(
    request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory, *, exclusive: bool
) -> Iterator[None]:
    if os.name != "posix":
        yield
        return

    from fcntl import LOCK_EX, LOCK_NB, flock

    base = tmp_path_factory.getbasetemp()
    worker = getattr(request.config, "workerinput", None)
    directory = (base.parent if worker is not None else base) / "installed-local-slots"
    directory.mkdir(mode=0o700, exist_ok=True)
    started = time.monotonic()
    with ExitStack() as locks:
        slots = [locks.enter_context((directory / str(index)).open("a+b")) for index in range(2)]
        if exclusive:
            for slot in slots:
                flock(slot, LOCK_EX)
        else:
            preferred = int(worker["workerid"].removeprefix("gw")) % len(slots) if worker else 0
            for slot in (slots[preferred], slots[1 - preferred]):
                try:
                    flock(slot, LOCK_EX | LOCK_NB)
                except BlockingIOError:
                    continue
                break
            else:
                flock(slots[preferred], LOCK_EX)
        waited = time.monotonic() - started
        request.node.add_report_section(
            "setup", "installed-local-capacity", f"waited {waited:.3f}s"
        )
        yield


@pytest.fixture
def installed_local_capacity(
    request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory
) -> Iterator[None]:
    with _slots(request, tmp_path_factory, exclusive=False):
        yield


@pytest.fixture
def exclusive_installed_local_capacity(
    request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory
) -> Iterator[None]:
    with _slots(request, tmp_path_factory, exclusive=True):
        yield
