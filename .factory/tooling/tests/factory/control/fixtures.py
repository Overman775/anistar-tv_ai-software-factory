"""Read the ordered observations for a submitted run in a private test registry."""

from factory.contracts.runs import RunAddress, RunUpdate
from factory.database.sqlite.isolated_run_registry import Registry


def saved_facts(
    registry: Registry, run_id: str, after: str | None = None
) -> list[tuple[str, RunUpdate]]:
    project = registry.project_id()
    assert project is not None
    address = RunAddress(factory_id=project, run_id=run_id)
    _, facts = registry.read_facts(address, after)
    return facts
