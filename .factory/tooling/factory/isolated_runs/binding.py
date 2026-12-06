"""The receiver's run identity and ordering boundary inside the working environment."""

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Annotated

from pydantic import Field

from factory.environment import ISOLATED_CONTROL, settings
from factory.isolated_runs.contracts import Answer, InputText, Mode, Record, RunID
from factory.runtime.workflow_core import atomic_json, lock, require

CONTROL = ISOLATED_CONTROL


class Binding(Record):
    run_id: RunID
    workspace: str
    config_path: str
    task: InputText
    mode: Mode
    overlay_sha256: str | None = None
    source_branch: str | None = None
    resource_id: str | None = None
    start_attempt_id: Annotated[str, Field(pattern=r"^[0-9a-f]{32}$")] | None = None


class Lease(Record):
    run_id: RunID
    dispatch: Annotated[str, Field(pattern=r"^[0-9a-f]{32}$")]
    pool: str
    review_id: Annotated[str, Field(pattern=r"^code-review-[0-9a-f]{28}$")] | None = None


def request_worker(run_id: str, dispatch: str, pool: str, *, review_id: str | None = None) -> None:
    control = control_directory()
    require(control is not None, "Isolated worker needs an active run binding")
    assert control is not None
    leases = control / "leases"
    leases.mkdir(mode=0o700, exist_ok=True)
    request = Lease(run_id=run_id, dispatch=dispatch, pool=pool, review_id=review_id)
    path = leases / f"{dispatch}.request"
    if path.is_file():
        require(Lease.model_validate_json(path.read_bytes()) == request, "Worker request changed")
    else:
        atomic_json(path, request.model_dump(mode="json"))
    receipt = leases / f"{dispatch}.granted"
    require(receipt.is_file(), "QUEUED_CAPACITY: retry this assignment ticket after host admission")
    require(Lease.model_validate_json(receipt.read_bytes()) == request, "Worker lease mismatch")


def read_binding(directory: Path) -> Binding:
    return Binding.model_validate_json((directory / "start.json").read_bytes())


def control_directory() -> Path | None:
    path = settings().get(CONTROL)
    return Path(path) if path else None


def uses_factory_overlay(root: Path) -> bool:
    control = control_directory()
    if control is None:
        return False
    binding = read_binding(control)
    return Path(binding.workspace) == root.resolve() and binding.overlay_sha256 is not None


def overlay_path(path: str) -> bool:
    return (
        path == "AGENTS.md"
        or (
            path.startswith(".factory/")
            and not path.startswith((".factory/.venv/", ".factory/memory/"))
        )
        or path == ".factory/memory/USER.md"
    )


def managed_workspace(root: Path, config: str) -> Mode | None:
    control = control_directory()
    if control is None:
        return None
    binding = read_binding(control)
    require(
        Path(binding.workspace) == root and root / binding.config_path == Path(config),
        "Implement workspace or configuration differs from the isolated run binding",
    )
    return binding.mode


@contextmanager
def mutation(root: Path, *, config: str | None = None) -> Iterator[str | None]:
    """Serialize a managed Implement mutation against the receiver's stop."""
    control = control_directory()
    if control is None:
        yield None
        return
    with lock(control / "receiver.lock", wait=True):
        binding = read_binding(control)
        require(Path(binding.workspace) == root, "Implement workspace differs from run binding")
        if config is not None:
            require(
                root / binding.config_path == Path(config),
                "Implement configuration differs from run binding",
            )
        require(not (control / "stop.json").exists(), "Stop was recorded for this run")
        yield binding.run_id


def read_answer(directory: Path) -> Answer | None:
    path = directory / "answer.json"
    return Answer.model_validate_json(path.read_bytes()) if path.is_file() else None
