"""Validate direct-worker cessation and accounting independently of Codex JSONL."""

from dataclasses import asdict
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from factory.runtime.workflow import Ledger

from factory.isolated_runs import macos_worker as local
from factory.isolated_runs.pydantic_worker.policy import Assignment
from factory.runtime.observability.usage import DirectRequest


def _bound_assignment(invocation: Path, address: dict[str, object], request: object) -> Assignment:
    intent = local._read_json(invocation / "intent.json")
    if (
        not isinstance(intent, dict)
        or not isinstance(request, dict)
        or intent.get("address") != address
        or request.get("address") != address
        or intent.get("request_sha256") != local._digest_json(request)
    ):
        raise ValueError("Invalid direct worker assignment")
    return Assignment.model_validate(request.get("pydantic"))


def valid_result(
    invocation: Path, address: dict[str, object], request: object, body: dict[str, object]
) -> bool:
    operation = address["operation_key"]
    helper = body.get("helper")
    if not isinstance(helper, dict) or local._read_json(invocation / "started.json") != {
        **helper,
        "operation": operation,
    }:
        return False
    rows = body.get("pydantic_requests")
    completed = body.get("status") == "completed"
    if (
        not isinstance(rows, list)
        or body.get("status") not in ("completed", "failed")
        or type(body.get("exit_code")) is not int
        or body["exit_code"] != (0 if completed else 1)
        or completed
        and (
            not rows
            or body.get("protocol_error") is not None
            or not isinstance(body.get("snapshot"), dict)
        )
    ):
        return False
    try:
        assignment = _bound_assignment(invocation, address, request)
        if rows != observed_requests(
            invocation, address, assignment, terminal=True, completed=completed
        ):
            return False
        if body.get("workspace") == "uncreated":
            return (
                not completed
                and not rows
                and not (invocation / "workspace-stopped").exists()
                and not (invocation / "requests.json").exists()
            )
        stopped = invocation / "workspace-stopped"
        if (
            body.get("workspace") != "removed"
            or stopped.is_symlink()
            or stopped.read_text(encoding="ascii") != operation
        ):
            return False
    except ValueError, OSError:
        return False
    return True


def observed_requests(
    invocation: Path,
    address: dict[str, object],
    assignment: Assignment,
    *,
    terminal: bool = False,
    completed: bool = False,
) -> list[dict[str, object]]:
    """A crash can leave a final send without a response. Never infer its cost."""
    path = invocation / "requests.json"
    if not path.exists() and not path.is_symlink():
        return []
    batch = local._read_json(path)
    if (
        not isinstance(batch, dict)
        or batch.get("address") != address
        or not isinstance(batch.get("requests"), list)
        or not batch["requests"]
        or len(batch["requests"]) > assignment.request_limit
    ):
        raise ValueError("Direct worker request binding mismatch")
    observed = []
    total = 0
    for sequence, raw in enumerate(batch["requests"], 1):
        row = DirectRequest.model_validate(raw)
        receipt = row.receipt
        more = sequence < len(batch["requests"])
        if (
            row.harness != assignment.harness
            or receipt.session != address["handle"]
            or receipt.request != f"{receipt.session}.{sequence}"
            or terminal
            and row.ended is None
            or (completed or more)
            and row.status != "ok"
        ):
            raise ValueError("Direct worker request session mismatch")
        _check_receipt(assignment, row)
        limit = assignment.route.limits.get("max_plan_tokens")
        if limit is not None and row.status == "ok":
            assert receipt.usage is not None and receipt.usage.total_tokens is not None
            total += receipt.usage.total_tokens
            if (completed and total > limit) or (more and total >= limit):
                raise ValueError("Subscription limit violated")
        observed.append(row.model_dump(exclude_none=True))
    return observed


def _check_receipt(assignment: Assignment, row: DirectRequest) -> None:
    route, receipt = assignment.route, row.receipt
    claude = route.provider == "claude-agent"
    openrouter = route.provider == "openrouter"
    if (
        receipt.provider != route.provider
        or receipt.model not in (None, route.model)
        or receipt.basis != route.basis
        or receipt.scope != route.scope
        or receipt.previous_usage is not None
        or receipt.tokens is not None
        or (not openrouter and (receipt.cost is not None or row.downstream_provider is not None))
        or (claude and (row.http_status is not None or row.body_bytes is not None))
        or (receipt.cost is not None and receipt.cost.currency != "USD")
    ):
        raise ValueError("Unexpected direct provider receipt")
    if row.status == "unsent" and any(
        v is not None for v in (row.http_status, receipt.cost, receipt.usage, receipt.model)
    ):
        raise ValueError("Unsent request has a receipt")
    if row.status != "ok":
        return
    usage = receipt.usage
    if (
        row.ended is None
        or receipt.model != route.model
        or (not claude and (row.http_status != 200 or not row.body_bytes))
        or usage is None
        or usage.input_tokens is None
        or usage.output_tokens is None
    ):
        raise ValueError("Incomplete direct provider receipt")
    cached = (usage.cache_read_input_tokens or 0) + (usage.cache_creation_input_tokens or 0)
    expected = usage.input_tokens + usage.output_tokens + (cached if claude else 0)
    if (
        (not openrouter and not expected)
        or usage.total_tokens != expected
        or (not claude and cached > usage.input_tokens)
        or (usage.thought_tokens or 0) > usage.output_tokens
    ):
        raise ValueError("Inconsistent direct token counts")


def hold_interrupted(
    ledger: Ledger, directory: Path, node_id: str, dispatch: str, reason: str
) -> None:
    """Preserve interrupted charges on Stop or recovery without inferring cessation."""
    from factory.runtime.implement_runtime import _attempt_address
    from factory.runtime.scheduling.dispatch import mark_unknown

    with ledger.locked():
        state = ledger.read()
        attempt = state["nodes"][node_id]
        if attempt.get("dispatch_id") != dispatch or attempt["status"] not in {
            "running",
            "unknown",
        }:
            return
        address = asdict(_attempt_address(ledger, node_id))
        try:
            invocation = local._invocation_path(directory, dispatch)
            request = local._read_json(invocation / "request.json")
            assignment = _bound_assignment(invocation, address, request)
            rows = observed_requests(invocation, address, assignment)
        except ValueError, OSError:
            rows = []
            reason += " (direct usage evidence is invalid)"
        if attempt["status"] == "running":
            mark_unknown(attempt, reason)
        elif not rows or any(
            event.get("dispatch_id") == dispatch and event.get("pydantic_requests") == rows
            for event in state["events"]
        ):
            return
        ledger.save(
            state,
            "unknown",
            node=node_id,
            reason=reason,
            dispatch_id=dispatch,
            pydantic_requests=rows,
        )
