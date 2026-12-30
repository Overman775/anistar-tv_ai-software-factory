"""Read a correlated workflow timeline without starting an exporter."""

from pathlib import Path

from factory.runtime.observability.export_feed import ObservationReader
from factory.runtime.observability.observations import Observation
from factory.runtime.observability.projection import observe

ROOT_SPANS = {"factory.run", "factory.process.usage"}


def timeline(
    root: Path,
    run: str,
    dispatch: str | None = None,
    *,
    reader: ObservationReader,
    expected_project: str | None = None,
) -> list[Observation]:
    records = reader.read_run(root, run, expected_project=expected_project)
    observations = [
        item for record in records for item in observe(record, include_linked_checks=True)
    ]
    if dispatch is not None:
        attempts = {
            item.span_id
            for item in observations
            if item.name in {"factory.attempt", "factory.acpx.assignment", "factory.native.usage"}
            and item.attributes.get("factory.dispatch.id") == dispatch
        }
        if not attempts:
            raise LookupError("Unknown workflow dispatch")
        observations = [
            item
            for item in observations
            if item.name in ROOT_SPANS
            or item.attributes.get("factory.dispatch.id") == dispatch
            or any(link.span_id in attempts for link in item.links)
        ]
    return sorted(
        observations,
        key=lambda item: (
            item.name not in ROOT_SPANS,
            item.start_ns is None,
            item.start_ns or 0,
            item.span_id,
        ),
    )
