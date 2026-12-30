"""Build correlated observations from committed workflow, lookup and Teacher records."""

from collections.abc import Iterator, Mapping

from factory.contracts.runs import (
    RunUsage,
    RunWaitUsage,
    RunWorkRef,
    TokenUsage,
    UsageAttempt,
    UsageCharge,
    UsageReceipt,
    UsageTime,
)
from factory.runtime.observability.acpx_usage import Session
from factory.runtime.observability.epic_usage import (
    Attribution,
    CountedTime,
    EpicUsage,
    Owner,
    UsageLine,
    calculate,
    native_receipt_key,
    single_run,
)
from factory.runtime.observability.export_feed import (
    EpicObservation,
    ObservationSource,
    ProcessUsageObservation,
    RunObservation,
    SearchObservation,
    TransportCall,
)
from factory.runtime.observability.observations import (
    Observation,
    ObservationEvent,
    ObservationLink,
    ReportReference,
    Scalar,
    ident,
    nanos,
)
from factory.runtime.observability.usage import token_total


def token_usage(epic: EpicUsage) -> TokenUsage:
    measured = [line for line in epic.lines if token_total(line.counters) is not None]
    unallocated = [
        value for line in epic.unallocated if (value := token_total(line.counters)) is not None
    ]
    return TokenUsage(
        tokens=epic.token_total,
        unallocated_tokens=sum(unallocated) if unallocated else None,
        measured_receipts=len(measured),
        observed_receipts=sum(
            any(value is not None for value in line.counters.values()) for line in epic.lines
        ),
        measured_attempts=len(
            {next(iter(line.owners)) for line in measured if len(line.owners) == 1}
        ),
        eligible_attempts=len(epic.attempts),
        shared_sessions=epic.shared_sessions,
    )


def _usage_coverage(epic: EpicUsage, totals: TokenUsage) -> str:
    if totals.tokens is None:
        return "partial" if epic.lines or epic.gaps else "unavailable"
    if epic.gaps or totals.measured_receipts != totals.observed_receipts:
        return "partial"
    return "complete"


def _time_view(time: CountedTime) -> UsageTime:
    return UsageTime(seconds=time.seconds, measured=time.measured, eligible=time.eligible)


def _work_refs(values: frozenset[Owner]) -> tuple[RunWorkRef, ...]:
    return tuple(RunWorkRef(run_id=run, id=item) for run, item in sorted(values))


def usage_view(
    epic: EpicUsage, project: str, waits: dict[str, RunWaitUsage], gaps: list[str]
) -> RunUsage:
    return RunUsage(
        run_id=epic.root,
        project_id=project,
        outcomes=dict(sorted(epic.outcomes.items())),
        accepted_tasks=_work_refs(epic.accepted_tasks),
        attempts=tuple(
            UsageAttempt(run_id=run, id=item, outcome=epic.attempt_outcomes.get((run, item)))
            for run, item in sorted(epic.attempts)
        ),
        repairs=_work_refs(epic.repairs),
        commands=_work_refs(epic.commands),
        token_usage=token_usage(epic),
        tokens_by_outcome=dict(sorted(epic.tokens_by_outcome.items())),
        receipts=tuple(
            UsageReceipt(
                id=ident(*line.identity[0], *line.identity[1:], size=16),
                scope=line.identity[1],
                owners=_work_refs(line.owners),
                role=line.attribution.role,
                provider=line.attribution.provider,
                model=line.attribution.model,
                counters=dict(sorted(line.counters.items())),
                charge=UsageCharge(amount=line.charge.amount, currency=line.charge.currency)
                if line.charge is not None
                else None,
                model_response=line.model_response,
            )
            for line in epic.lines
        ),
        elapsed=_time_view(epic.elapsed),
        attempt_time=_time_view(epic.attempt_time),
        command_time=_time_view(epic.command_time),
        waits=waits,
        model_responses=epic.model_responses,
        parent_model_responses=epic.parent_model_responses,
        parent_wait_model_responses=epic.parent_wait_model_responses,
        reconciliations=epic.reconciliations,
        automatic_recoveries=epic.automatic_recoveries,
        owner_actions=epic.owner_actions,
        teacher_jobs=epic.teacher_jobs,
        gaps=tuple(sorted(set(epic.gaps) | set(gaps))),
    )


def span(
    name: str,
    trace: str,
    key: str,
    parent: str | None,
    start: int | None,
    end: int | None,
    fields: Mapping[str, Scalar | None],
    *,
    failed: bool = False,
    reports: tuple[ReportReference, ...] = (),
) -> Observation:
    return Observation(
        name,
        ident(trace, size=16),
        key,
        parent,
        min(start, end) if start is not None and end is not None else start,
        end,
        failed,
        {k: v for k, v in fields.items() if v is not None},
        reports=reports,
    )


def transport_span(record: RunObservation, call: TransportCall) -> Observation:
    start = int(call.start * 1_000_000_000)
    end = int(call.end * 1_000_000_000) if call.end is not None else None
    coverage = None
    if call.operation == "prompt":
        if call.tools is None:
            coverage = "unavailable"
        elif call.tools.partial or call.outcome in ("interrupted", "unconfirmed"):
            coverage = "partial"
        else:
            coverage = "parsed"
    result = span(
        "factory.acpx.transport",
        record.run,
        ident(record.run, "transport", str(call.ordinal)),
        ident(record.run, call.dispatch),
        start,
        end,
        {
            "factory.run.id": record.run,
            "factory.project.id": record.project,
            "factory.dispatch.id": call.dispatch,
            "factory.node.id": call.node,
            "factory.transport.operation": call.operation,
            "factory.outcome": call.outcome,
            "factory.transport.stale": call.stale,
            "factory.transport.exit_code": call.exit_code,
            "factory.acpx.tool_stream": coverage,
            "error.type": call.outcome if call.outcome in ("failure", "interrupted") else None,
        },
        failed=call.outcome in ("failure", "interrupted"),
    )
    if call.tools is not None:
        for (kind, status), count in sorted(call.tools.counts.items()):
            result.events.append(
                ObservationEvent(
                    "factory.acpx.tool.summary",
                    end,
                    {
                        "factory.tool.kind": kind,
                        "factory.tool.status": status,
                        "factory.tool.count": count,
                    },
                )
            )
    return result


_NORMALIZED_COUNTERS = {
    "input_tokens": "gen_ai.usage.input_tokens",
    "output_tokens": "gen_ai.usage.output_tokens",
    "cache_read_input_tokens": "gen_ai.usage.cache_read.input_tokens",
    "cache_creation_input_tokens": "gen_ai.usage.cache_creation.input_tokens",
    "uncached_input_tokens": "factory.usage.uncached_input_tokens",
    "non_read_input_tokens": "factory.usage.non_read_input_tokens",
    "thought_tokens": "factory.usage.thought_tokens",
    "total_tokens": "factory.usage.total_tokens",
    "derived_total_tokens": "factory.usage.derived_total_tokens",
}
_REPORTED_COUNTERS = (
    "input_tokens",
    "output_tokens",
    "cache_read_input_tokens",
    "cache_creation_input_tokens",
)


def _usage_fields(line: UsageLine, *, prompt: bool) -> dict[str, Scalar | None]:
    fields: dict[str, Scalar | None] = {
        public: line.counters.get(metric) for metric, public in _NORMALIZED_COUNTERS.items()
    }
    if prompt:
        fields.update(
            {
                f"factory.acpx.reported_{name}": line.reported.get(name)
                for name in _REPORTED_COUNTERS
            }
        )
        fields["factory.acpx.thought_tokens"] = line.reported.get("thought_tokens")
        fields["factory.acpx.total_tokens"] = line.reported.get("total_tokens")
    else:
        fields.update(
            {
                f"factory.usage.reported_{name}": line.counters.get(f"reported_{name}")
                for name in (*_REPORTED_COUNTERS, "thought_tokens")
            }
        )
    return fields


def _trace_lines(
    epic: EpicUsage, source: RunObservation | ProcessUsageObservation
) -> Iterator[UsageLine]:
    """Cancellations belong in the trace without becoming usage receipts."""
    yield from epic.lines
    for item in source.native:
        if item.direct and item.direct.status == "unsent":
            yield UsageLine(
                native_receipt_key(source.run, item.receipt),
                frozenset({(source.run, item.dispatch)}),
                Attribution(None, item.receipt.provider, None),
                {},
                None,
                direct=item.direct,
            )


def _usage_detail(
    run: str,
    line: UsageLine,
    common: Mapping[str, Scalar | None],
    end: int | None,
    attempts: Mapping[str, str],
    assignments: Mapping[str, list[str]],
    nodes: Mapping[str, str],
    observed_at: Mapping[str, int],
) -> Observation:
    session, counter_scope, request = line.identity
    billing = counter_scope == "session_charge"
    prompt = counter_scope == "acpx_request"
    native = session[0] == "native-local"
    owners = sorted(dispatch for owner_run, dispatch in line.owners if owner_run == run)
    owner = owners[0] if len(owners) == 1 and not billing else None
    parent = attempts.get(owner) if owner is not None else None
    scope = {
        "acpx_request": "acpx_prompt",
        "response": "request" if native else "model_response",
        "turn": "turn",
        "session_charge": "session_cumulative",
    }[counter_scope]
    at = observed_at.get(owner, end) if owner is not None else end
    direct = line.direct
    attributes: dict[str, Scalar | None] = {}
    if direct:
        attributes = {
            "factory.worker.harness": direct.harness,
            "factory.provider.route": direct.downstream_provider,
            "factory.response.sha256": direct.response_id,
            "factory.request.bytes": None if direct.status == "unsent" else direct.body_bytes,
            "factory.request.tools": direct.tools,
            "factory.request.status": direct.status,
            "http.response.status_code": direct.http_status,
        }
    detail = span(
        "factory.pydantic.request"
        if direct
        else "factory.acpx.session"
        if billing
        else ("factory.native.usage" if native else "factory.acpx.request.usage"),
        run,
        ident(run, "measurement", *session, counter_scope, request),
        parent or ident(run),
        int(direct.started * 1_000_000_000) if direct else at,
        int(direct.ended * 1_000_000_000) if direct and direct.ended is not None else at,
        {
            **common,
            **attributes,
            **_usage_fields(line, prompt=prompt),
            "factory.node.id": nodes.get(owner) if owner is not None else None,
            "factory.dispatch.id": owner,
            "factory.request.id": ident("request", *session, counter_scope, request, size=16)
            if not billing
            else None,
            "factory.usage.scope": scope if not billing else None,
            "factory.usage.basis": (
                (line.basis or "unknown") if "input_tokens" in line.counters else "unknown"
            )
            if not billing
            else None,
            "factory.usage.parent_missing": True if not billing and parent is None else None,
            "factory.usage.coverage": "partial"
            if not billing
            and not (direct and direct.status == "unsent")
            and token_total(line.counters) is None
            else None,
            "gen_ai.provider.name": line.attribution.provider,
            "gen_ai.response.model": line.attribution.model,
            "factory.cost.amount": line.charge.amount if line.charge else None,
            "factory.cost.currency": line.charge.currency if line.charge else None,
            "factory.cost.scope": scope if line.charge else None,
            "factory.cost.source": "observed" if line.charge else None,
        },
        failed=direct is not None and direct.status != "ok",
    )
    links = {
        key
        for dispatch in owners
        for key in ([attempts[dispatch]] if dispatch in attempts else assignments.get(dispatch, []))
    }
    detail.links.extend(ObservationLink(detail.trace_id, key) for key in sorted(links))
    return detail


def session_spans(
    record: RunObservation, session: Session, end: int | None, attempts: Mapping[str, str]
) -> Iterator[Observation]:
    run = record.run
    suffix = (session.cwd, session.acpx_record_id or "")
    session_key = ident(run, "acpx", session.connection, session.name, *suffix)
    fields = {
        "factory.run.id": run,
        "factory.project.id": record.project,
        "factory.acpx.session": session.name,
        "factory.acpx.connection": session.connection,
    }
    yield span(
        "factory.acpx.session",
        run,
        session_key,
        ident(run),
        end,
        end,
        {
            **fields,
            "factory.acpx.collection": session.collection,
            "factory.acpx.collection_error": session.collection_error,
        },
    )
    for attempt in sorted(session.attempts, key=lambda item: item.dispatch_id):
        parent = attempts.get(attempt.dispatch_id)
        binding = span(
            "factory.acpx.assignment",
            run,
            ident(run, "assignment", session_key, attempt.dispatch_id),
            parent or ident(run),
            end,
            end,
            {
                **fields,
                "factory.dispatch.id": attempt.dispatch_id,
                "factory.agent": attempt.agent,
                "factory.role": attempt.role,
                "factory.harness": attempt.harness,
                "gen_ai.request.model": attempt.requested_model,
                "factory.effective_model": attempt.effective_model,
                "factory.requested_effort": attempt.requested_effort,
                "factory.usage.parent_missing": True if parent is None else None,
            },
        )
        binding.links.append(ObservationLink(binding.trace_id, session_key))
        yield binding


def workflow_milestones(record: RunObservation) -> Iterator[ObservationEvent]:
    markers = [
        (e.node, e.decision, e.target) for e in record.events if e.kind == "correction_decided"
    ]
    if markers != [(c.node, c.decision, c.to_profile) for c in record.corrections]:
        raise ValueError("Correction event differs from its graph decision")
    details = iter(record.corrections)
    for event in record.events:
        if event.kind not in {"retry", "revised", "accepted", "correction_decided"}:
            continue
        fields: dict[str, Scalar] = {}
        if event.node:
            fields["factory.node.id"] = event.node
        if event.kind == "retry" and event.stage in {
            "static",
            "tests",
            "docs",
            "review",
            "recovery",
        }:
            fields["factory.retry.stage"] = event.stage
        if event.kind == "correction_decided":
            if event.decision in {"blocked", "human", "retry", "escalate"}:
                fields["factory.correction.decision"] = event.decision
            if event.target:
                fields["factory.correction.to_profile"] = event.target
            correction = next(details)
            fields.update(
                {
                    "factory.correction.from_profile": correction.from_profile,
                    "factory.correction.cause": correction.cause,
                    "factory.dispatch.id": correction.author_dispatch,
                    "factory.correction.evidence_node": correction.evidence_node,
                    "factory.correction.evidence_dispatch": correction.evidence_dispatch,
                }
            )
        yield ObservationEvent(f"factory.run.{event.kind}", int(event.at * 1_000_000_000), fields)


def run_spans(
    record: RunObservation, *, include_linked_checks: bool = False
) -> Iterator[Observation]:
    run = record.run
    end = nanos(record.at) if record.at is not None else None
    common = {"factory.run.id": run, "factory.project.id": record.project}
    root = ident(run)
    started = end
    starts: dict[str, tuple[str, int, str | None, str | None]] = {}
    source = record.for_usage()
    engine_dispatches: set[str] = set()
    finishes: dict[str, tuple[int, str | None]] = {}
    for entry in record.events:
        event, node, dispatch = entry.kind, entry.node, entry.dispatch
        when = int(entry.at * 1_000_000_000)
        if event == "archived":
            end = when
        elif event == "created":
            started = when
        elif event == "reserved" and node and dispatch:
            starts[dispatch] = node, when, entry.role, entry.harness
        elif event == "verification_started" and dispatch:
            engine_dispatches.add(dispatch)
        elif (
            dispatch is not None
            and dispatch in starts
            and node == starts[dispatch][0]
            and (event == "finished" or (event == "reconciled" and entry.status == "blocked"))
        ):
            finishes[dispatch] = when, entry.outcome or entry.status
    run_span = span(
        "factory.run",
        run,
        root,
        None,
        started,
        end,
        {**common, "factory.outcome": record.status},
    )
    run_span.events.extend(workflow_milestones(record))
    yield run_span
    attempts = {dispatch: ident(run, dispatch) for dispatch in starts}
    nodes = {dispatch: node for dispatch, (node, _, _, _) in starts.items()}
    for dispatch, (node, begin, role, harness) in starts.items():
        # A missing terminal event gives only a reservation instant.
        stop, result = finishes.get(dispatch, (None, None))
        yield span(
            "factory.attempt",
            run,
            attempts[dispatch],
            root,
            begin,
            stop if stop is not None and stop >= begin else None,
            {
                **common,
                "factory.node.id": node,
                "factory.dispatch.id": dispatch,
                "factory.outcome": result,
                "factory.attempt.current": dispatch in record.current_dispatches,
                "factory.role": role,
                "factory.harness": harness,
            },
            failed=result in {"FAIL", "BLOCKED", "blocked"},
            reports=(record.reports[dispatch],) if dispatch in record.reports else (),
        )
    for dispatch, lesson, revision, outcome, search, search_uid in record.applications:
        applied_at = finishes[dispatch][0] if dispatch in finishes else end
        applied = span(
            "factory.lesson.applied",
            run,
            ident(run, "application", dispatch, lesson, revision),
            ident(run, dispatch),
            applied_at,
            applied_at,
            {
                **common,
                "factory.dispatch.id": dispatch,
                "factory.lesson.id": lesson,
                "factory.lesson.revision": revision,
                "factory.report.outcome": outcome,
                "factory.lesson.search.id": search,
            },
            reports=(record.reports[dispatch],) if dispatch in record.reports else (),
        )
        if search_uid:
            applied.links.append(ObservationLink(applied.trace_id, ident(search_uid)))
        yield applied
    assignments: dict[str, list[str]] = {}
    for session in sorted(
        source.sessions,
        key=lambda item: (item.connection, item.name, item.cwd, item.acpx_record_id or ""),
    ):
        for item in session_spans(record, session, end, attempts):
            assigned = item.attributes.get("factory.dispatch.id")
            if isinstance(assigned, str):
                assignments.setdefault(assigned, []).append(item.span_id)
            yield item
    for call in record.transports:
        yield transport_span(record, call)
    checks = source.checks if include_linked_checks else record.checks
    for check in checks:
        start = int(check.start * 1_000_000_000) if check.start is not None else None
        review = check.source_run if include_linked_checks else None
        yield span(
            "factory.check",
            run,
            ident(run, "linked-review-check", review, check.execution)
            if review is not None
            else ident(run, "check", check.execution),
            root if review or check.dispatch in engine_dispatches else ident(run, check.dispatch),
            start,
            int(check.end * 1_000_000_000) if check.end is not None else None,
            {
                **common,
                "factory.review.run.id": review,
                "factory.node.id": check.node,
                "factory.dispatch.id": check.dispatch,
                "factory.execution.id": check.execution,
                "factory.check.id": check.check,
                "factory.outcome": check.status,
                "factory.check.exit_code": check.exit_code,
            },
            failed=check.status in ("FAIL", "BLOCKED"),
        )
    epic = calculate(single_run(source))
    observed_at = {dispatch: at for dispatch, (at, _) in finishes.items()}
    for entry in source.events:
        if entry.dispatch is not None and entry.kind in {
            "pilot_worker_stopped",
            "managed_review_usage",
        }:
            observed_at[entry.dispatch] = int(entry.at * 1_000_000_000)
            if entry.node is not None:
                nodes.setdefault(entry.dispatch, entry.node)
    at = (
        end
        if end is not None
        else next((int(entry.at * 1_000_000_000) for entry in reversed(source.events)), None)
    )
    for line in _trace_lines(epic, source):
        yield _usage_detail(run, line, common, at, attempts, assignments, nodes, observed_at)
    if epic.lines or epic.gaps:
        totals = token_usage(epic)
        yield span(
            "factory.run.usage",
            run,
            ident(run, "usage"),
            root,
            at,
            at,
            {
                **common,
                "factory.usage.tokens": totals.tokens,
                "factory.usage.unallocated_tokens": totals.unallocated_tokens,
                "factory.usage.measured_receipts": totals.measured_receipts,
                "factory.usage.observed_receipts": totals.observed_receipts,
                "factory.usage.measured_attempts": totals.measured_attempts,
                "factory.usage.eligible_attempts": totals.eligible_attempts,
                "factory.usage.shared_sessions": totals.shared_sessions,
                "factory.usage.coverage": _usage_coverage(epic, totals),
            },
        )


def observe(
    record: ObservationSource, *, include_linked_checks: bool = False
) -> Iterator[Observation]:
    if isinstance(record, RunObservation):
        yield from run_spans(record, include_linked_checks=include_linked_checks)
        return
    if isinstance(record, ProcessUsageObservation):
        end = nanos(record.at) if record.at is not None else None
        parent = ident(record.run)
        common = {
            "factory.run.id": record.run,
            "factory.project.id": record.project,
            "factory.process": record.process,
        }
        epic = calculate(EpicObservation(record.run, record.project, (), process=record))
        yield span(
            "factory.process.usage",
            record.run,
            parent,
            None,
            end,
            end,
            {**common, "factory.usage.coverage": _usage_coverage(epic, token_usage(epic))},
        )
        nodes = {item.dispatch: item.node for item in record.native}
        for line in _trace_lines(epic, record):
            yield _usage_detail(record.run, line, common, end, {}, {}, nodes, {})
        return
    uid, end = record.uid, nanos(record.at)
    if isinstance(record, SearchObservation):
        search = record.search
        run = search.run_id
        fields: dict[str, Scalar | None] = {
            "factory.run.id": run,
            "factory.node.id": search.node_id,
            "factory.dispatch.id": search.dispatch_id,
            "factory.lesson.search.id": search.id,
            "factory.search.status": search.status,
            "factory.search.matches": len(search.matches),
            "error.type": search.error_type,
        }
        result = span(
            "factory.lesson.search",
            run or uid,
            ident(uid),
            ident(run, search.dispatch_id) if run and search.dispatch_id else None,
            end - search.elapsed_ms * 1_000_000,
            end,
            fields,
            failed=search.status == "error",
        )
        for rank, hit in enumerate(search.matches, 1):
            result.events.append(
                ObservationEvent(
                    "factory.lesson.match",
                    end,
                    {
                        "factory.lesson.id": hit["id"],
                        "factory.lesson.scope": hit["scope"],
                        "factory.lesson.revision": hit["revision"],
                        "factory.search.rank": rank,
                    },
                )
            )
    else:
        job = record.job
        run = job.incident if job.kind == "accept" else None
        evidence = job.incidents or {}

        report_groups = {
            incident: tuple(
                ReportReference(r["dispatch_id"], r["path"], r["sha256"])
                for r in info.reports
                if r["run_id"] == run
            )
            for incident, info in evidence.items()
        }
        reports = tuple(dict.fromkeys(ref for group in report_groups.values() for ref in group))
        if job.cancelled_by:
            outcome = "cancelled"
        elif job.done:
            outcome = "completed"
        elif job.waiting_for:
            outcome = "waiting"
        else:
            outcome = "pending"
        result = span(
            "factory.teacher.job",
            run or uid,
            ident(uid),
            ident(run) if run else None,
            nanos(record.created),
            end if job.done else None,
            {
                "factory.run.id": run,
                "factory.teacher.id": record.key,
                "factory.teacher.kind": job.kind,
                "factory.teacher.operation": job.route(),
                "factory.outcome": outcome,
            },
            reports=reports,
        )
        if run:
            dispatches = sorted({ref.dispatch_id for ref in reports})
            result.links.extend(ObservationLink(result.trace_id, ident(run, d)) for d in dispatches)
        for change in job.changes:
            change_reports = report_groups.get(change.incident, ())
            result.events.append(
                ObservationEvent(
                    "factory.lesson.change",
                    nanos(change.at),
                    {
                        "factory.lesson.id": change.id,
                        "factory.lesson.scope": change.scope,
                        "factory.lesson.revision": change.revision,
                        "factory.lesson.action": change.action,
                        "factory.lesson.confirmed": change.confirmed,
                    },
                    reports=change_reports,
                )
            )
    if record.project is not None:
        result.attributes["factory.project.id"] = record.project
    yield result
