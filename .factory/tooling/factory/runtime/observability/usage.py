"""Scoped provider receipts and token accounting shared by workflow and Retro."""

import json
from collections import defaultdict
from collections.abc import Iterable
from pathlib import Path
from typing import Annotated, Literal

from pydantic import AliasChoices, BaseModel, ConfigDict, Field, StringConstraints

from factory.runtime.workflow_core import digest

Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
Count = Annotated[int, Field(ge=0)]
type Basis = Literal[
    "unknown",
    "codex",
    "claude",
    "otel",
    "openrouter-v1",
    "opencode-acp-usage-v1",
    "codex-acp-usage-v1",
]


class Usage(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", allow_inf_nan=False)
    input_tokens: Count | None = None
    output_tokens: Count | None = None
    cache_creation_input_tokens: Count | None = Field(
        default=None,
        validation_alias=AliasChoices("cache_creation_input_tokens", "cache_write_input_tokens"),
    )
    cache_read_input_tokens: Count | None = Field(
        default=None,
        validation_alias=AliasChoices("cache_read_input_tokens", "cached_input_tokens"),
    )
    thought_tokens: Count | None = Field(
        default=None, validation_alias=AliasChoices("thought_tokens", "reasoning_output_tokens")
    )
    total_tokens: Count | None = None


class Charge(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", allow_inf_nan=False)
    currency: Text
    amount: Annotated[float, Field(ge=0)]


class Measurement(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    session: Text
    request: Text
    scope: Literal["request", "turn"] = "request"
    basis: Basis = "unknown"
    provider: Text | None = None
    model: Text | None = None
    usage: Usage | None = None
    previous_usage: Usage | None = None
    tokens: Count | None = None
    cost: Charge | None = None

    def scoped(self) -> Usage:
        if self.usage is None:
            return Usage(total_tokens=self.tokens)
        if self.previous_usage is None:
            return self.usage
        older = self.previous_usage.model_dump()
        return Usage.model_validate(
            {
                field: value - older[field]
                for field, value in self.usage.model_dump().items()
                if value is not None and older[field] is not None
            }
        )


class DirectRequest(BaseModel):
    """Content-free evidence for a direct HTTP send or a Claude Agent turn."""

    model_config = ConfigDict(strict=True, extra="forbid", allow_inf_nan=False)
    harness: Literal["coder", "freehand"]
    started: float
    ended: float | None = None
    status: Literal["unsent", "unknown", "rejected", "invalid", "ok"] = "unknown"
    http_status: int | None = None
    body_bytes: Count | None = None
    downstream_provider: (
        Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][-A-Za-z0-9. _/]{0,63}$")] | None
    ) = None
    response_id: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")] | None = None
    tools: Count
    receipt: Measurement


class NativeObservation(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    dispatch: str
    node: str
    direct: DirectRequest | None = None
    receipt: Measurement
    counters: dict[str, int | None]

    @classmethod
    def from_receipt(cls, dispatch: str, node: str, receipt: Measurement) -> NativeObservation:
        return cls(
            dispatch=dispatch,
            node=node,
            receipt=receipt,
            counters=counters(receipt.scoped(), receipt.basis),
        )


class ProcessUsageRow(BaseModel):
    """Local SQL projection of one measured standalone receipt."""

    model_config = ConfigDict(strict=True, extra="forbid")
    dispatch: str | None
    session: str
    request: str
    scope: Literal["request", "turn"]
    basis: Basis
    provider: str | None
    model: str | None
    cost: Charge | None
    counters: dict[str, int | None]
    raw: Usage | None
    baseline: Usage | None


def receipt_source_key(receipt: Measurement) -> tuple[str, str, str]:
    """Resolve report metadata for a measured standalone line by its source identity."""
    return digest(receipt.session.encode()), receipt.scope, digest(receipt.request.encode())


def agreed[T](items: list[T]) -> T | None:
    first = items[0]
    return first if all(item == first for item in items) else None


def counters(usage: Usage, basis: Basis) -> dict[str, int | None]:
    if basis == "unknown":
        return {
            **{
                f"reported_{field}": value
                for field, value in usage.model_dump().items()
                if field != "total_tokens"
            },
            "total_tokens": usage.total_tokens,
        }
    incoming = usage.input_tokens
    read, write = usage.cache_read_input_tokens, usage.cache_creation_input_tokens
    thought = usage.thought_tokens
    output = usage.output_tokens
    ordinary = non_read = inclusive = None
    if basis == "opencode-acp-usage-v1":
        if (
            incoming is None
            or output is None
            or usage.total_tokens != incoming + output + (thought or 0) + (read or 0) + (write or 0)
        ):
            return counters(usage, "unknown")
        # This exact bridge omits zero-valued optional counters.
        thought, read, write = thought or 0, read or 0, write or 0
        output += thought
    if basis in {"claude", "opencode-acp-usage-v1", "codex-acp-usage-v1"}:
        ordinary = incoming
        if incoming is not None and write is not None:
            non_read = incoming + write
            if read is not None:
                inclusive = non_read + read
    elif basis in {"codex", "otel", "openrouter-v1"}:
        inclusive = incoming
        if incoming is not None and read is not None and read + (write or 0) <= incoming:
            non_read = incoming - read
            if write is not None and write <= non_read:
                ordinary = non_read - write
    return {
        "input_tokens": inclusive,
        "uncached_input_tokens": ordinary,
        "non_read_input_tokens": non_read,
        "cache_read_input_tokens": read,
        "cache_creation_input_tokens": write,
        "output_tokens": output,
        "thought_tokens": thought,
        "total_tokens": usage.total_tokens,
        "derived_total_tokens": (
            inclusive + output
            if usage.total_tokens is None and inclusive is not None and output is not None
            else None
        ),
    }


def read_receipts(path: Path | None) -> list[Measurement]:
    return [] if path is None else validated_receipts(json.loads(path.read_bytes()))


def validated_receipts(data: object) -> list[Measurement]:
    if not isinstance(data, list):
        raise ValueError("Expected a list of provider measurements")
    rows = [Measurement.model_validate(row) for row in data]
    for row in rows:
        if row.usage is not None and row.tokens is not None:
            raise ValueError("Use detailed usage or a legacy token total")
        if row.previous_usage is not None and (
            row.usage is None or row.scope != "turn" or row.basis == "unknown"
        ):
            raise ValueError("Cumulative snapshots need a counter basis and a delimited turn")
        detail = row.scoped()
        if (
            row.basis in {"codex", "otel", "openrouter-v1"}
            and detail.input_tokens is not None
            and (
                (detail.cache_read_input_tokens or 0) + (detail.cache_creation_input_tokens or 0)
                > detail.input_tokens
            )
        ):
            raise ValueError("Cache counters exceed inclusive input")
        if row.cost is None and all(value is None for value in detail.model_dump().values()):
            raise ValueError("Usage file requires a measured counter or cost")
    return [
        row
        for session in sorted({row.session for row in rows})
        for row in new_receipts(
            session,
            (),
            sorted((row for row in rows if row.session == session), key=lambda row: row.request),
        )
    ]


def _precedes(end: Usage | None, start: Usage | None) -> bool:
    if end is None or start is None:
        return False
    beginning = start.model_dump()
    shared = {
        field: (left, right)
        for field, left in end.model_dump().items()
        if left is not None and (right := beginning[field]) is not None
    }
    comparable = "total_tokens" in shared or {"input_tokens", "output_tokens"} <= shared.keys()
    return comparable and all(left <= right for left, right in shared.values())


def disjoint_turns(left: Measurement, right: Measurement) -> bool:
    if left.previous_usage is None and right.previous_usage is None:
        return True
    return (
        left.basis == right.basis
        and left.previous_usage is not None
        and right.previous_usage is not None
        and (
            _precedes(left.usage, right.previous_usage)
            or _precedes(right.usage, left.previous_usage)
        )
    )


def new_receipts(
    handle: str | None, known: Iterable[Measurement], incoming: Iterable[Measurement]
) -> list[Measurement]:
    """Validate and deduplicate reports from one bound dispatch."""
    previous = {(row.session, row.request): row for row in known}
    scopes = {row.session: row.scope for row in previous.values()}
    result = []
    for row in incoming:
        if row.session != handle:
            raise ValueError("Usage must name the bound session")
        key = row.session, row.request
        existing = previous.get(key)
        if existing is not None and existing != row:
            raise ValueError("Conflicting usage for the same request")
        if scopes.setdefault(row.session, row.scope) != row.scope:
            raise ValueError("Do not mix request and turn totals for a session")
        if existing is None:
            if row.scope == "turn" and any(
                row.session == other.session and not disjoint_turns(row, other)
                for other in previous.values()
            ):
                raise ValueError("Cannot confirm disjoint cumulative usage windows")
            result.append(row)
            previous[key] = row
    return result


def archived_receipts(rows: Iterable[NativeObservation]) -> list[NativeObservation]:
    """Keep the existing SQL and span projections until their switches to measured rows."""
    first: dict[tuple[str, str], NativeObservation] = {}
    for row in rows:
        first.setdefault((row.receipt.session, row.receipt.request), row)
    return list(first.values())


def token_total(fields: dict[str, int | None]) -> int | None:
    """A normalized receipt contributes its one reported or exactly derived total."""
    reported = fields.get("total_tokens")
    return fields.get("derived_total_tokens") if reported is None else reported


def coverage(rows: Iterable[dict[str, int | None]]) -> dict[str, dict[str, int]]:
    totals: dict[str, int] = defaultdict(int)
    counts: dict[str, int] = defaultdict(int)
    for row in rows:
        for name, value in row.items():
            if value is not None:
                counts[name] += 1
                if not name.startswith("reported_"):
                    totals[name] += value
    return {
        name: {"observations": count} | ({"observed": totals[name]} if name in totals else {})
        for name, count in counts.items()
    }
