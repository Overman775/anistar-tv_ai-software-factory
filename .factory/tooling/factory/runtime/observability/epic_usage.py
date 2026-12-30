"""Calculate local epic usage from committed observations."""

from collections import defaultdict
from dataclasses import dataclass, field
from hashlib import sha256
from itertools import combinations, pairwise, product
from re import fullmatch

from pydantic import ValidationError

from factory.runtime.observability import usage
from factory.runtime.observability.acpx_usage import Cost, ManagedUsageReceipt, Session
from factory.runtime.observability.export_feed import (
    EpicObservation,
    RunObservation,
    TeacherObservation,
)

type Owner = tuple[str, str]
type SessionKey = tuple[str, ...]
type ReceiptKey = tuple[SessionKey, str, str]


@dataclass(frozen=True)
class Attribution:
    role: str | None
    provider: str | None
    model: str | None


@dataclass(frozen=True)
class UsageLine:
    identity: ReceiptKey
    owners: frozenset[Owner]
    attribution: Attribution
    counters: dict[str, int | None]
    charge: usage.Charge | None
    model_response: bool = False
    basis: usage.Basis | None = None
    reported: dict[str, int | None] = field(default_factory=dict)
    direct: usage.DirectRequest | None = None


@dataclass(frozen=True)
class CountedTime:
    seconds: float | None
    measured: int
    eligible: int


@dataclass(frozen=True)
class EpicUsage:
    root: str
    project: str | None
    outcomes: dict[str, str]
    accepted_tasks: frozenset[Owner]
    attempts: frozenset[Owner]
    model_responses: int | None
    repairs: frozenset[Owner]
    commands: frozenset[Owner]
    reconciliations: int
    owner_actions: int
    elapsed: CountedTime
    attempt_time: CountedTime
    command_time: CountedTime
    attempt_outcomes: dict[Owner, str]
    parent_model_responses: int | None
    teacher_jobs: tuple[str, ...]
    lines: tuple[UsageLine, ...]
    shared_sessions: int
    gaps: tuple[str, ...]
    # These distinctions require provenance that older local evidence does not carry.
    automatic_recoveries: int | None = None
    parent_wait_model_responses: int | None = None

    @property
    def token_total(self) -> int | None:
        return _sum_tokens(self.lines)

    @property
    def tokens_by_outcome(self) -> dict[str, int | None]:
        return {
            status: _sum_tokens(
                tuple(
                    line
                    for line in self.lines
                    if line.owners and {self.outcomes[run] for run, _ in line.owners} == {status}
                )
            )
            for status in set(self.outcomes.values())
        }

    @property
    def unallocated(self) -> tuple[UsageLine, ...]:
        return tuple(line for line in self.lines if len(line.owners) != 1)


def _sum_tokens(lines: tuple[UsageLine, ...]) -> int | None:
    totals = [value for line in lines if (value := usage.token_total(line.counters)) is not None]
    return sum(totals) if totals else None


@dataclass
class _Receipt:
    fields: dict[str, int | None]
    charge: usage.Charge | None = None
    provider: str | None = None
    model: str | None = None
    response: bool = False
    native: tuple[usage.Measurement, ...] = ()
    owners: set[Owner] = field(default_factory=set)
    as_of: float | None = None
    session_id: str | None = None
    basis: usage.Basis | None = None
    reported: dict[str, int | None] = field(default_factory=dict)


@dataclass(frozen=True)
class _BillingClaim:
    checkout: str
    connection: str
    local_session: tuple[str, str]
    record_digest: str | None
    thread_digest: str | None
    charge: usage.Charge
    owners: set[Owner]
    as_of: float | None


@dataclass
class _Inventory:
    roles: dict[Owner, str | None] = field(default_factory=dict)
    repairs: set[Owner] = field(default_factory=set)
    commands: set[Owner] = field(default_factory=set)
    accepted: set[Owner] = field(default_factory=set)
    reconciliations: int = 0
    owner_actions: int = 0
    starts: dict[Owner, float] = field(default_factory=dict)
    ends: dict[Owner, float] = field(default_factory=dict)
    attempt_outcomes: dict[Owner, str] = field(default_factory=dict)
    command_intervals: list[tuple[float, float]] = field(default_factory=list)
    run_intervals: list[tuple[float, float]] = field(default_factory=list)

    def add(self, record: RunObservation) -> None:
        run = record.run
        pending_repairs: set[str] = set()
        created = archived = None
        for event in record.events:
            if event.kind == "created":
                created = event.at
            elif event.kind == "archived":
                archived = event.at
            elif event.kind == "accepted" and event.node:
                self.accepted.add((run, event.task or event.node))
            elif event.kind in {"pilot_answer_accepted", "approval_resumed"}:
                self.owner_actions += 1
            elif event.kind == "reconciled":
                self.reconciliations += 1
            if event.repair_node:
                pending_repairs.add(event.repair_node)
            if event.dispatch is None:
                continue
            owner = run, event.dispatch
            self.roles[owner] = event.role or self.roles.get(owner)
            if event.kind == "reserved":
                self.starts.setdefault(owner, event.at)
                if event.role == "implementer" and event.node in pending_repairs:
                    self.repairs.add(owner)
                    pending_repairs.remove(event.node)
            elif event.kind == "finished" or (
                event.kind == "reconciled" and event.status == "blocked"
            ):
                self.ends.setdefault(owner, event.at)
                if outcome := event.outcome or event.status:
                    self.attempt_outcomes.setdefault(owner, outcome)
        for dispatch in record.current_dispatches:
            self.roles.setdefault((run, dispatch), None)
        if created is not None and archived is not None and created <= archived:
            self.run_intervals.append((created, archived))
        for check in record.checks:
            key = check.source_run or run, check.execution
            if key in self.commands:
                continue
            self.commands.add(key)
            if check.start is not None and check.end is not None and check.start <= check.end:
                self.command_intervals.append((check.start, check.end))


def _time(intervals: list[tuple[float, float]], eligible: int) -> CountedTime:
    return CountedTime(
        sum(end - start for start, end in intervals) if intervals else None,
        len(intervals),
        eligible,
    )


def _elapsed(intervals: list[tuple[float, float]], eligible: int) -> CountedTime:
    return CountedTime(
        max(end for _, end in intervals) - min(start for start, _ in intervals)
        if len(intervals) == eligible and intervals
        else None,
        len(intervals),
        eligible,
    )


def _identity(raw: str) -> str:
    return sha256(raw.encode()).hexdigest()


def _verified_codex_thread(receipt: ManagedUsageReceipt) -> str | None:
    thread = receipt.acpSessionId
    if (
        receipt.collection == "ok"
        and receipt.collection_error is None
        and receipt.counter_scope == "model_response"
        and receipt.basis == "codex"
        and thread
        and fullmatch("[0-9a-f]{64}", thread)
        and receipt.request_token_usage
        and all(
            fullmatch("[0-9a-f]{64}", request)
            and any(value is not None for value in counts.model_dump().values())
            for request, counts in receipt.request_token_usage.items()
        )
    ):
        return thread
    return None


def _record_key(session: Session, record_digest: str) -> SessionKey:
    return ("acpx", session.cwd, session.connection, record_digest)


def _session_key(session: Session, run: str) -> SessionKey:
    if session.acpx_record_id:
        return _record_key(session, _identity(session.acpx_record_id))
    return ("acp-local", run, session.cwd, session.connection, _identity(session.name))


def _receipt_session(key: SessionKey, session: Session, receipt: ManagedUsageReceipt) -> SessionKey:
    if thread := _verified_codex_thread(receipt):
        # The supervisor verifies the Codex rollout thread and checkout before
        # committing response usage. An ACP ID alone is local to its server.
        return ("issued", "codex-thread", thread)
    if receipt.acpxRecordId:
        return _record_key(session, receipt.acpxRecordId)
    return key


def _unverified_managed(receipt: ManagedUsageReceipt) -> bool:
    return (
        receipt.collection != "ok"
        or receipt.collection_error is not None
        or (receipt.counter_scope == "model_response" and _verified_codex_thread(receipt) is None)
    )


def _session_rows(
    key: SessionKey,
    session: Session,
    owners: set[Owner],
    record: RunObservation,
    billing: list[_BillingClaim],
) -> list[tuple[ReceiptKey, _Receipt]]:
    rows = []
    run = record.run
    observed = {
        event.dispatch: event.at
        for event in record.events
        if event.kind in {"pilot_worker_stopped", "managed_review_usage"}
    }
    archived = next(
        (event.at for event in reversed(record.events) if event.kind == "archived"), None
    )
    managed = [attempt for attempt in session.attempts if attempt.managed_usage is not None]
    raw_session = session.acp_session_id or session.agent_session_id
    session_id = _identity(raw_session) if raw_session else None
    if managed:
        for attempt in managed:
            receipt = attempt.managed_usage
            assert receipt is not None
            response = receipt.counter_scope == "model_response"
            scope = "response" if response else "acpx_request"
            binding = {(run, attempt.dispatch_id)}
            receipt_session = receipt.acpSessionId or session_id
            receipt_key = _receipt_session(key, session, receipt)
            verified = not _unverified_managed(receipt)
            # Failed collection does not establish when the billing
            # snapshot was made relative to a verified rollout.
            _add_billing(
                billing,
                session,
                run,
                binding,
                cost=receipt.cumulative_cost,
                record_digest=receipt.acpxRecordId,
                thread_digest=receipt_key[-1] if receipt_key[0] == "issued" else None,
                as_of=observed.get(attempt.dispatch_id) if verified else None,
            )
            if not verified:
                continue
            prompt_basis = (
                session
                if receipt.basis in {"unknown", session.usage_basis}
                else session.model_copy(update={"usage_basis": receipt.basis})
            )
            # The bridge reads the session's full set of request/response IDs.
            # Binding a snapshot to a worker alone does not allocate its history.
            for request, measured in receipt.request_token_usage.items():
                rows.append(
                    (
                        (receipt_key, scope, request),
                        _Receipt(
                            usage.counters(measured, receipt.basis)
                            if response
                            else prompt_basis.prompt_counters(measured),
                            model=receipt.effective_model,
                            response=response,
                            owners=binding,
                            session_id=receipt_session,
                            basis=receipt.basis if response else prompt_basis.usage_basis,
                            reported={} if response else measured.model_dump(),
                        ),
                    )
                )
    else:
        rows.extend(
            (
                (key, "acpx_request", _identity(request)),
                _Receipt(
                    session.prompt_counters(raw),
                    owners=owners,
                    session_id=session_id,
                    basis=session.usage_basis,
                    reported=raw.model_dump(),
                ),
            )
            for request, raw in (session.request_token_usage or {}).items()
        )
    archive_owners = {
        (run, attempt.dispatch_id)
        for attempt in session.attempts
        if attempt.managed_usage is None or not _unverified_managed(attempt.managed_usage)
    }
    if archive_owners:
        _add_billing(
            billing,
            session,
            run,
            archive_owners,
            cost=session.cumulative_cost,
            record_digest=_identity(session.acpx_record_id) if session.acpx_record_id else None,
            as_of=archived,
        )
    return rows


def _record_aliases(session: Session) -> dict[SessionKey, set[SessionKey]]:
    aliases: dict[SessionKey, set[SessionKey]] = defaultdict(set)
    for attempt in session.attempts:
        receipt = attempt.managed_usage
        if receipt is not None and receipt.acpxRecordId:
            record = _record_key(session, receipt.acpxRecordId)
            origin = _receipt_session(record, session, receipt)
            if origin[0] == "issued":
                aliases[record].add(origin)
    return aliases


def _resolve_aliases(
    rows: list[tuple[ReceiptKey, _Receipt]],
    aliases: dict[SessionKey, set[SessionKey]],
    gaps: set[str],
) -> list[tuple[ReceiptKey, _Receipt]]:
    resolved = []
    for (session, scope, request), claim in rows:
        targets = aliases.get(session, {session})
        if len(targets) != 1:
            gaps.add("Conflicting verified session aliases")
            continue
        resolved.append(((next(iter(targets)), scope, request), claim))
    return resolved


def measured_session_charge(cost: Cost | None) -> usage.Charge | None:
    """Convert the historical optional billing fields independently of token evidence."""
    if cost is None or cost.amount is None or cost.currency is None:
        return None
    try:
        return usage.Charge(amount=cost.amount, currency=cost.currency)
    except ValidationError:
        # ACPX allowed blank currency in stored receipts. No charge can be attributed.
        return None


def _add_billing(
    billing: list[_BillingClaim],
    session: Session,
    run: str,
    owners: set[Owner],
    *,
    cost: Cost | None,
    record_digest: str | None,
    thread_digest: str | None = None,
    as_of: float | None,
) -> None:
    charge = measured_session_charge(cost)
    if charge is not None:
        billing.append(
            _BillingClaim(
                session.cwd,
                session.connection,
                (run, _identity(session.name)),
                record_digest
                if record_digest and fullmatch("[0-9a-f]{64}", record_digest)
                else None,
                thread_digest,
                charge,
                owners,
                as_of,
            )
        )


def _unkeyed_billing(claims: list[_BillingClaim]) -> SessionKey | None:
    threads = {claim.thread_digest for claim in claims}
    if len(threads) == 1 and (thread := claims[0].thread_digest) is not None:
        return ("thread", thread)
    local_sessions = {claim.local_session for claim in claims}
    if len(local_sessions) == 1:
        return ("local", *claims[0].local_session)
    return None


def _resolve_billing(
    billing: list[_BillingClaim], gaps: set[str]
) -> list[tuple[ReceiptKey, _Receipt]]:
    partitions: dict[tuple[str, str, str], list[_BillingClaim]] = defaultdict(list)
    for claim in billing:
        partitions[claim.checkout, claim.connection, claim.charge.currency].append(claim)
    rows: list[tuple[ReceiptKey, _Receipt]] = []
    for (checkout, connection, currency), claims in partitions.items():
        identified = [
            (digest, claim) for claim in claims if (digest := claim.record_digest) is not None
        ]
        if identified:
            if len(identified) != len(claims):
                gaps.add("Ambiguous ACPX billing record identity")
            # An unidentified amount may repeat any of these record totals.
            # It cannot change their amount, time order or claimants.
            rows.extend(
                (
                    (
                        ("acpx-billing", checkout, connection, digest),
                        "session_charge",
                        currency,
                    ),
                    _Receipt({}, claim.charge, owners=claim.owners, as_of=claim.as_of),
                )
                for digest, claim in identified
            )
        elif (identity := _unkeyed_billing(claims)) is not None:
            key = (("acpx-billing", checkout, connection, *identity), "session_charge", currency)
            rows.extend(
                (key, _Receipt({}, claim.charge, owners=claim.owners, as_of=claim.as_of))
                for claim in claims
            )
        else:
            gaps.add("Ambiguous ACPX billing record identity")
    return rows


def _charge(key: ReceiptKey, claims: list[_Receipt], gaps: set[str]) -> usage.Charge | None:
    observations = [(claim.as_of, charge) for claim in claims if (charge := claim.charge)]
    amounts = {(charge.currency, charge.amount) for _, charge in observations}
    if len(amounts) <= 1:
        if not observations:
            return None
        charge = observations[0][1]
        # Preserve a measured zero with one wire representation in every view.
        return charge.model_copy(update={"amount": 0.0}) if charge.amount == 0 else charge
    if key[1] == "session_charge" and all(at is not None for at, _ in observations):
        ordered = sorted((at, charge.amount) for at, charge in observations if at is not None)
        if all(
            (before_time < after_time and before_amount <= after_amount)
            or before_amount == after_amount
            for (before_time, before_amount), (after_time, after_amount) in pairwise(ordered)
        ):
            return usage.Charge(currency=key[2], amount=ordered[-1][1])
    gaps.add("Conflicting measured costs")
    return None


def _unambiguous(
    rows: list[tuple[ReceiptKey, _Receipt]], gaps: set[str]
) -> list[tuple[ReceiptKey, _Receipt]]:
    # A plain ID can be compared across evidence sources only if the issuers
    # prove the sessions equal or distinct. Receipt contents cannot prove that.
    candidates: dict[str, set[SessionKey]] = defaultdict(set)
    for (session, _, _), claim in rows:
        if claim.session_id is not None:
            candidates[claim.session_id].add(session)
    disputed = {
        session
        for sessions in candidates.values()
        if len(sessions) > 1 and any(session[0] != "issued" for session in sessions)
        for session in sessions
    }
    if disputed:
        gaps.add("Ambiguous session issuing scope")
    return [(key, claim) for key, claim in rows if key[0] not in disputed]


def _merge(rows: list[tuple[ReceiptKey, _Receipt]], gaps: set[str]) -> dict[ReceiptKey, _Receipt]:
    collected: dict[ReceiptKey, list[_Receipt]] = defaultdict(list)
    for key, receipt in rows:
        collected[key].append(receipt)
    resolved: dict[ReceiptKey, _Receipt] = {}
    for key, claims in collected.items():
        values: dict[str, int | None] = {}
        native = tuple(item for claim in claims for item in claim.native)
        if len(native) > 1:
            native = tuple(
                {
                    item.model_dump_json(exclude={"provider", "model", "cost"}): item
                    for item in native
                }.values()
            )
        conflicting = {
            item.previous_usage.model_dump_json() if item.previous_usage else None
            for item in native
        }
        if len(conflicting) > 1:
            gaps.add("Conflicting snapshots for one receipt")
            # A rejected measurement can still overlap another window.
            resolved[key] = _Receipt({}, native=native)
            continue
        for field_name in sorted({name for claim in claims for name in claim.fields}):
            present = {
                value for claim in claims if (value := claim.fields.get(field_name)) is not None
            }
            values[field_name] = next(iter(present)) if len(present) == 1 else None
            if len(present) > 1:
                gaps.add("Conflicting counters for one receipt")
        totals = {
            total for claim in claims if (total := usage.token_total(claim.fields)) is not None
        }
        if len(totals) > 1:
            values["total_tokens"] = None
            values["derived_total_tokens"] = None
            gaps.add("Conflicting counters for one receipt")
        elif values.get("total_tokens") is not None:
            values["derived_total_tokens"] = None
        providers = {claim.provider for claim in claims if claim.provider is not None}
        models = {claim.model for claim in claims if claim.model is not None}
        bases = {claim.basis for claim in claims if claim.basis is not None}
        reported: dict[str, int | None] = {}
        for name in sorted({name for claim in claims for name in claim.reported}):
            observed = {
                value for claim in claims if (value := claim.reported.get(name)) is not None
            }
            if len(observed) == 1:
                reported[name] = next(iter(observed))
        if len(totals) > 1:
            reported.pop("total_tokens", None)
        resolved[key] = _Receipt(
            values,
            _charge(key, claims, gaps),
            next(iter(providers)) if len(providers) == 1 else None,
            next(iter(models)) if len(models) == 1 else None,
            any(claim.response for claim in claims),
            native,
            set().union(*(claim.owners for claim in claims)),
            basis=next(iter(bases)) if len(bases) == 1 else None,
            reported=reported,
        )
    return resolved


def _disjoint(receipts: dict[ReceiptKey, _Receipt], gaps: set[str]) -> dict[ReceiptKey, _Receipt]:
    by_session: dict[SessionKey, list[ReceiptKey]] = defaultdict(list)
    for key in receipts:
        by_session[key[0]].append(key)
    rejected: set[ReceiptKey] = set()
    for keys in by_session.values():
        granular = [key for key in keys if key[1] != "session_charge"]
        # Request and turn scopes can cover the same calls. The source supplies
        # no cross-scope membership map. Record the gap instead of adding them.
        if len({key[1] for key in granular}) > 1:
            gaps.add("Overlapping request and turn scopes")
            rejected.update(granular)
            continue
        windows = [
            (key, items) for key in granular if key[1] == "turn" and (items := receipts[key].native)
        ]
        for (left_key, left), (right_key, right) in combinations(windows, 2):
            if any(not usage.disjoint_turns(a, b) for a, b in product(left, right)):
                gaps.add("Cumulative windows overlap or a reset has no new session identity")
                rejected.update((left_key, right_key))
        if any(key[1] == "session_charge" for key in keys):
            # A charge scoped to the entire session already covers its requests.
            currencies = {key[2] for key in keys if key[1] == "session_charge"}
            for key in granular:
                if (charge := receipts[key].charge) is not None and (charge.currency in currencies):
                    receipts[key].charge = None
    return {key: receipt for key, receipt in receipts.items() if key not in rejected}


def _bound_sessions(record: RunObservation, tickets: set[str]) -> list[tuple[Session, set[str]]]:
    result = []
    for session in record.sessions:
        ids = {attempt.dispatch_id for attempt in session.attempts}
        if ids and (not tickets or ids.issubset(tickets)):
            result.append((session, ids))
    return result


def _incomplete(session: Session) -> bool:
    return session.collection != "ok" or any(
        attempt.managed_usage is not None and _unverified_managed(attempt.managed_usage)
        for attempt in session.attempts
    )


def native_receipt_key(run: str, measurement: usage.Measurement) -> ReceiptKey:
    return (
        ("native-local", run, _identity(measurement.session)),
        "response" if measurement.scope == "request" else "turn",
        _identity(measurement.request),
    )


def _local_receipts(
    native_rows: list[tuple[str, usage.NativeObservation]],
    rows: list[tuple[ReceiptKey, _Receipt]],
    gaps: set[str],
) -> dict[ReceiptKey, usage.DirectRequest]:
    direct: dict[ReceiptKey, usage.DirectRequest] = {}
    for run, item in native_rows:
        if item.direct and item.direct.status == "unsent":
            continue
        measurement = item.receipt
        response = measurement.scope == "request" and (
            item.direct is None or item.direct.status == "ok"
        )
        if item.direct and item.direct.status != "ok":
            gaps.add("Direct request outcome or charge is incomplete")
        owner = (run, item.dispatch)
        key = native_receipt_key(run, measurement)
        if item.direct:
            direct[key] = item.direct
        rows.append(
            (
                key,
                _Receipt(
                    item.counters,
                    measurement.cost,
                    measurement.provider,
                    measurement.model,
                    response,
                    (measurement,),
                    {owner},
                    session_id=key[0][-1],
                    basis=measurement.basis,
                ),
            )
        )
    return direct


def calculate(observation: EpicObservation) -> EpicUsage:
    root, project = observation.root, observation.project
    records = {
        record.run: record.for_usage()
        for record in observation.runs
        if record.project == project and (record.run == root or project is not None)
    }
    gaps = set(observation.gaps)
    inventory = _Inventory()
    rows: list[tuple[ReceiptKey, _Receipt]] = []
    billing: list[_BillingClaim] = []
    aliases: dict[SessionKey, set[SessionKey]] = defaultdict(set)
    shared: set[SessionKey] = set()
    session_owners: dict[SessionKey, set[Owner]] = defaultdict(set)
    native_rows = [(run, item) for run, record in records.items() for item in record.native]
    outcomes = {run: row.status for run, row in records.items()}
    process = observation.process
    if process is not None and process.run == root and process.project == project:
        outcomes[root] = process.status
        inventory.roles.update(
            {(root, dispatch): role for dispatch, role in process.dispatch_roles.items()}
        )
        native_rows.extend((root, item) for item in process.native)
    for run, record in records.items():
        gaps.update(record.gaps)
        inventory.add(record)
        tickets = {dispatch for run_id, dispatch in inventory.roles if run_id == run}
        for session, ids in _bound_sessions(record, tickets):
            session_key = _session_key(session, run)
            bindings = {(run, dispatch) for dispatch in ids}
            for attempt in session.attempts:
                inventory.roles.setdefault((run, attempt.dispatch_id), attempt.role)
            session_rows = _session_rows(session_key, session, bindings, record, billing)
            for source, origins in _record_aliases(session).items():
                aliases[source].update(origins)
            for identity, claim in session_rows:
                session_owners[identity[0]].update(claim.owners)
            if _incomplete(session):
                gaps.add("Session usage collection is incomplete")
            rows.extend(session_rows)
    direct = _local_receipts(native_rows, rows, gaps)
    billing_rows = _resolve_billing(billing, gaps)
    for source, targets in aliases.items():
        if len(targets) == 1:
            session_owners[next(iter(targets))].update(session_owners[source])
    rows = _resolve_aliases(rows, aliases, gaps)
    for key, claim in rows:
        if not claim.native:
            claim.owners = session_owners[key[0]] | claim.owners
    lines = []
    merged = _merge(_unambiguous(rows, gaps) + billing_rows, gaps)
    for key, receipt in sorted(_disjoint(merged, gaps).items()):
        if (
            not any(value is not None for value in receipt.fields.values())
            and receipt.charge is None
            and key not in direct
        ):
            continue
        owners = frozenset(receipt.owners)
        role = inventory.roles.get(next(iter(owners))) if len(owners) == 1 else None
        if len(owners) != 1 and key[0][0] != "acpx-billing":
            shared.add(key[0])
        lines.append(
            UsageLine(
                key,
                owners,
                Attribution(role, receipt.provider, receipt.model),
                receipt.fields,
                receipt.charge,
                receipt.response,
                receipt.basis,
                receipt.reported,
                direct.get(key),
            )
        )
    attempts = frozenset(inventory.roles)
    model_responses = sum(line.model_response for line in lines) or None
    measured = set().union(
        *(line.owners for line in lines if line.model_response and len(line.owners) == 1)
    )
    parent = {owner for owner, role in inventory.roles.items() if role == "coordinator"}
    if inventory.reconciliations:
        gaps.add("Reconciliation origin is not recorded")
    if parent:
        gaps.add("Parent responses do not identify a wait phase")
    return EpicUsage(
        root,
        project,
        outcomes,
        frozenset(inventory.accepted),
        attempts,
        model_responses,
        frozenset(inventory.repairs),
        frozenset(inventory.commands),
        inventory.reconciliations,
        inventory.owner_actions,
        _elapsed(inventory.run_intervals, len(outcomes)),
        _time(
            [
                (start, inventory.ends[owner])
                for owner, start in inventory.starts.items()
                if owner in inventory.ends and start <= inventory.ends[owner]
            ],
            len(attempts),
        ),
        _time(inventory.command_intervals, len(inventory.commands)),
        inventory.attempt_outcomes,
        sum(
            line.model_response and len(line.owners) == 1 and line.owners <= parent
            for line in lines
        )
        if parent and measured & parent
        else None,
        tuple(sorted({row.uid for row in observation.teachers if row.project == project})),
        tuple(lines),
        len(shared),
        tuple(sorted(gaps)),
    )


def single_run(
    record: RunObservation, teachers: tuple[TeacherObservation, ...] = ()
) -> EpicObservation:
    return EpicObservation(record.run, record.project, (record,), teachers)
