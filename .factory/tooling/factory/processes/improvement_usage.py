"""Report measured usage for standalone, cycle and child workflow runs."""

import json
from collections import defaultdict
from collections.abc import Iterator
from dataclasses import asdict
from pathlib import Path
from typing import Any

from factory.database.provider import current_database
from factory.processes.improvement_trials import budget_status
from factory.processes.records import Attempt, ProcessRun
from factory.runtime.observability.epic_usage import EpicUsage, calculate, single_run
from factory.runtime.observability.export_feed import (
    EpicObservation,
    ProcessUsageObservation,
    RunObservation,
)
from factory.runtime.observability.usage import (
    Charge,
    coverage,
    new_receipts,
    token_total,
    validated_receipts,
)
from factory.runtime.observability.usage import (
    Measurement as Measurement,
)
from factory.runtime.workflow_core import acceptance_guard, graph_identity, require


def read(path: Path | None, action: str) -> tuple[list[Measurement], dict[str, str]]:
    if path is None:
        return [], {}
    require(action == "report", "Usage belongs to the bound worker report")
    raw = json.loads(path.read_bytes())
    return validated_receipts(raw), {"usage": graph_identity(raw)}


def _receipts(attempt: Attempt) -> Iterator[Measurement]:
    for entry in attempt.evidence:
        if "usage" in entry:
            yield Measurement.model_validate(entry["usage"])


def receive(
    attempt: Attempt,
    rows: list[Measurement],
    run: ProcessRun | None = None,
    *,
    runner: str = "native",
) -> None:
    """Keep the report's claim with its bound dispatch."""
    if not rows:
        return
    require(runner == "native", "Only native workers accept a usage file")
    for row in acceptance_guard(new_receipts, attempt.handle, _receipts(attempt), rows):
        attempt.evidence.append({"usage": row.model_dump(mode="json", exclude_none=True)})


type Counters = dict[str, int | None]
type UsageRow = tuple[set[str], Counters]
type CostRow = tuple[set[str], Charge]


def _summary(
    tickets: set[str], rows: list[UsageRow], costs: list[CostRow], *, inventory_known: bool = True
) -> dict[str, Any]:
    totals: dict[str, float] = defaultdict(float)
    priced: dict[str, set[str]] = defaultdict(set)
    measured: set[str] = set()
    for dispatches, charge in costs:
        totals[charge.currency] += charge.amount
        if len(dispatches) == 1:
            priced[charge.currency].update(dispatches)
    for dispatches, fields in rows:
        if len(dispatches) == 1 and token_total(fields) is not None:
            measured.update(dispatches)
    indicators = coverage(fields for _, fields in rows)
    reported = indicators.get("total_tokens", {}).get("observed")
    derived = indicators.get("derived_total_tokens", {}).get("observed")
    return {
        "tokens": (reported or 0) + (derived or 0)
        if reported is not None or derived is not None
        else None,
        "measured_dispatches": len(measured),
        "total_dispatches": len(tickets) if inventory_known else None,
        "token_observations": len(rows),
        "token_coverage": indicators,
        "costs": {
            currency: {
                "amount": amount,
                "observations": sum(charge.currency == currency for _, charge in costs),
                "measured_dispatches": len(priced[currency]),
            }
            for currency, amount in totals.items()
        },
    }


def process_usage(run: ProcessRun) -> dict[str, Any]:
    project = run.subject.get("project")
    source = ProcessUsageObservation(
        run.run_id,
        run.process,
        project if isinstance(project, str) else None,
        None,
        list(run.state.usage()),
        run.state.terminal or "active",
        run.state.usage_roles(),
    )
    measured = calculate(EpicObservation(source.run, source.project, (), process=source))
    return _measured_summary(measured, inventory_known=True)


def workflow_usage(record: RunObservation) -> dict[str, Any]:
    record = record.for_usage()
    tickets = record.current_dispatches | {
        event.dispatch for event in record.events if event.dispatch
    }
    usage = calculate(single_run(record))
    result = _workflow_summary(usage, inventory_known=bool(record.events))
    result["total_dispatches"] = (
        len(tickets) if tickets or (record.events and not result["token_observations"]) else None
    )
    return result | {
        "elapsed": asdict(usage.elapsed),
        "attempt_time": asdict(usage.attempt_time),
        "command_time": asdict(usage.command_time),
        "accepted_tasks": len(usage.accepted_tasks) if record.events else None,
        "repairs": len(usage.repairs) if record.events else None,
        "reconciliations": usage.reconciliations if record.events else None,
        "owner_actions": usage.owner_actions if record.events else None,
    }


def _token_rows(usage: EpicUsage) -> list[UsageRow]:
    return [
        ({f"{run}/{dispatch}" for run, dispatch in line.owners}, line.counters)
        for line in usage.lines
        if any(value is not None for value in line.counters.values())
    ]


def _measured_summary(usage: EpicUsage, *, inventory_known: bool) -> dict[str, Any]:
    rows = _token_rows(usage)
    costs = [
        ({f"{run}/{dispatch}" for run, dispatch in line.owners}, line.charge)
        for line in usage.lines
        if line.charge is not None
    ]
    tickets = {f"{run}/{dispatch}" for run, dispatch in usage.attempts}
    return _summary(tickets, rows, costs, inventory_known=inventory_known)


def _workflow_summary(usage: EpicUsage, *, inventory_known: bool) -> dict[str, Any]:
    result = _measured_summary(usage, inventory_known=True)
    if not usage.attempts and (not inventory_known or result["token_observations"]):
        result["total_dispatches"] = None
    return result | {
        "measured_requests": sum(token_total(line.counters) is not None for line in usage.lines),
        "unattributed_sessions": usage.shared_sessions,
        "gaps": usage.gaps,
    }


def report(run: ProcessRun) -> dict[str, Any]:
    result = {"cycle": process_usage(run)}
    child = run.state.facts.get("child") or {}
    if trials := child.get("trials"):
        result["paired_eval"] = budget_status(trials)
    if run_id := child.get("run_id"):
        repo = Path(run.subject["intake"]["repository"])
        try:
            project = run.subject.get("project")
            if not isinstance(project, str):
                raise LookupError("The cycle has no pinned project identity")
            observation = current_database().observations.read_epic(
                repo, run_id, expected_project=project
            )
            if not observation.runs:
                raise LookupError("Implement usage is unavailable")
            result["implement"] = {
                "run_id": run_id,
                **_workflow_summary(calculate(observation), inventory_known=True),
            }
        except (ValueError, OSError, LookupError, StopIteration) as exc:
            result["implement"] = {
                "run_id": run_id,
                "tokens": None,
                "total_dispatches": None,
                "gap": str(exc),
            }
    return result
