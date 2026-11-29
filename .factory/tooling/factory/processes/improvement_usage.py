"""Report measured usage for standalone, cycle and child workflow runs."""

import json
from collections import defaultdict
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from factory.database.provider import current_database
from factory.processes.improvement_trials import budget_status
from factory.processes.records import Attempt, ProcessRun
from factory.runtime.observability.export_feed import RunObservation
from factory.runtime.observability.usage import (
    Charge,
    coverage,
    new_receipts,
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
    """Commit a receipt once across the process, including replacement dispatches."""
    if not rows:
        return
    require(runner == "native", "Only native workers accept a usage file")
    known = (
        (
            prior
            for attempts in run.state.attempts.values()
            for item in attempts
            for prior in _receipts(item)
        )
        if run is not None
        else _receipts(attempt)
    )
    for row in acceptance_guard(new_receipts, attempt.handle, known, rows):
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
        if len(dispatches) == 1 and (
            fields.get("total_tokens") is not None or fields.get("derived_total_tokens") is not None
        ):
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
    tickets = {
        attempt.dispatch
        for attempts in run.state.attempts.values()
        for attempt in attempts
        if attempt.handle
    }
    rows: list[UsageRow] = []
    costs: list[CostRow] = []
    for item in run.state.usage():
        if any(value is not None for value in item.counters.values()):
            rows.append(({item.dispatch}, item.counters))
        if item.receipt.cost is not None:
            costs.append(({item.dispatch}, item.receipt.cost))
    return _summary(tickets, rows, costs)


def workflow_usage(record: RunObservation) -> dict[str, Any]:
    tickets = record.current_dispatches | {e.dispatch for e in record.events if e.dispatch}
    rows: list[UsageRow] = []
    costs: list[CostRow] = []
    shared_sessions = 0
    sessions = set()
    for session in record.sessions:
        ids = {a.dispatch_id for a in session.attempts}
        if not ids or (tickets and not ids.issubset(tickets)):
            continue
        key = (session.cwd, session.connection, session.acpx_record_id or session.name)
        if key in sessions:
            continue
        sessions.add(key)
        observed = [
            session.prompt_counters(usage) for usage in (session.request_token_usage or {}).values()
        ]
        observed = [
            fields for fields in observed if any(value is not None for value in fields.values())
        ]
        rows.extend((ids, fields) for fields in observed)
        charge = session.cumulative_cost
        actual_cost = bool(charge and charge.amount is not None and charge.currency)
        if charge and charge.amount is not None and charge.currency:
            costs.append((ids, Charge(currency=charge.currency, amount=charge.amount)))
        if len(ids) > 1 and (observed or actual_cost):
            shared_sessions += 1
    for observation in record.native:
        ids = {observation.dispatch}
        if any(value is not None for value in observation.counters.values()):
            rows.append((ids, observation.counters))
        if observation.receipt.cost is not None:
            costs.append((ids, observation.receipt.cost))
    return _summary(
        tickets, rows, costs, inventory_known=bool(tickets or (record.events and not rows))
    ) | {
        "measured_requests": sum(
            fields.get("total_tokens") is not None or fields.get("derived_total_tokens") is not None
            for _, fields in rows
        ),
        "unattributed_sessions": shared_sessions,
    }


def report(run: ProcessRun) -> dict[str, Any]:
    result = {"cycle": process_usage(run)}
    child = run.state.facts.get("child") or {}
    if trials := child.get("trials"):
        result["paired_eval"] = budget_status(trials)
    if run_id := child.get("run_id"):
        repo = Path(run.subject["intake"]["repository"])
        try:
            records = current_database().observations.read_run(repo, run_id)
            record = next(r for r in records if isinstance(r, RunObservation) and r.run == run_id)
            result["implement"] = {"run_id": run_id, **workflow_usage(record)}
        except (ValueError, OSError, LookupError, StopIteration) as exc:
            result["implement"] = {
                "run_id": run_id,
                "tokens": None,
                "total_dispatches": None,
                "gap": str(exc),
            }
    return result
