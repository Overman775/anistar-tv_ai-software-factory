"""Deliver retained factory traces and diagnostic logs directly over OTLP/HTTP."""

import hashlib
import random
import re
import sys
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from email.utils import parsedate_to_datetime
from http.client import HTTPConnection, HTTPException, HTTPSConnection
from itertools import batched, chain, islice
from pathlib import Path
from typing import Literal, cast
from urllib.parse import urlsplit

from google.protobuf.message import DecodeError
from opentelemetry.proto.collector.logs.v1.logs_service_pb2 import (
    ExportLogsServiceRequest,
    ExportLogsServiceResponse,
)
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (
    ExportTraceServiceRequest,
    ExportTraceServiceResponse,
)
from opentelemetry.proto.logs.v1.logs_pb2 import SeverityNumber
from opentelemetry.proto.trace.v1.trace_pb2 import Span

from factory.database.provider import current_database
from factory.database.sqlite.adapter import storage_lock
from factory.diagnostics.diagnostic_journal import DiagnosticJournal
from factory.diagnostics.events import event
from factory.diagnostics.records import error_code
from factory.environment import settings
from factory.logging_config import finish, initialize
from factory.runtime.observability import export_policy
from factory.runtime.observability.configuration import SECRET_REFERENCE
from factory.runtime.observability.export_feed import (
    ExportEvent,
    ExportFeed,
    MissingObservationSource,
    TraceCursor,
)
from factory.runtime.observability.journal_logs import JournalLog, project_log
from factory.runtime.observability.otlp_fields import attributes
from factory.runtime.observability.otlp_projection import project
from factory.runtime.workflow_core import relative
from factory.secret_reader import EnvironmentSecretReader, SecretReader

_BATCH_SIZE = 128


class MissingSecret(ValueError):
    """A named header credential is absent from the selected source."""


class SinkError(Exception):
    def __init__(
        self,
        message: str,
        *,
        transient: bool = False,
        retry_after: float | None = None,
        code: str = "receiver_protocol",
    ) -> None:
        super().__init__(message)
        self.code = code
        self.transient = transient
        self.retry_after = retry_after


def retry_after_seconds(value: str | None) -> float | None:
    if value is None:
        return None
    value = value.strip()
    if re.fullmatch(r"[0-9]+", value):
        # HTTP delay-seconds saturate on overflow (RFC 9111, section 1.2.2).
        return min(float(value), float(2**31))
    try:
        deadline = parsedate_to_datetime(value)
        if deadline.tzinfo is None:
            return None
        return max(0.0, deadline.timestamp() - time.time())
    except TypeError, ValueError, OverflowError, OSError:
        return None


@dataclass(frozen=True)
class Receiver:
    url: str
    headers: dict[str, str] = field(repr=False)
    service: str = "overfactory"

    secrets: SecretReader | None = field(default=None, repr=False)
    scope: export_policy.DeliveryScope | None = field(default=None, repr=False)

    def request_headers(self) -> dict[str, str]:
        def substitute(match: re.Match[str]) -> str:
            name = match[1]
            value = self.secrets.read_secret(name) if self.secrets is not None else None
            if not value or not value.strip():
                raise MissingSecret(name)
            if not re.fullmatch(r"[ -~]+", value):
                raise ValueError("Invalid telemetry credential")
            return value

        return {
            name: SECRET_REFERENCE.sub(substitute, template)
            for name, template in self.headers.items()
        }

    def send(self, spans: tuple[Span, ...]) -> int:
        payload = ExportTraceServiceRequest()
        resource = payload.resource_spans.add()
        resource.resource.attributes.extend(attributes({"service.name": self.service}))
        scope = resource.scope_spans.add()
        scope.scope.name = "overfactory"
        scope.scope.version = "2"
        scope.spans.extend(spans)
        return self._post(payload.SerializeToString(deterministic=True), len(spans), _trace_result)

    def send_logs(self, logs: list[JournalLog]) -> int:
        payload = ExportLogsServiceRequest()
        resource = payload.resource_logs.add()
        resource.resource.attributes.extend(attributes({"service.name": self.service}))
        scope = resource.scope_logs.add()
        scope.scope.name = "overfactory.diagnostics"
        for record in logs:
            log = scope.log_records.add(
                time_unix_nano=record.timestamp, severity_text=record.level, event_name=record.name
            )
            log.severity_number = cast("SeverityNumber.ValueType", record.severity)
            log.body.string_value = record.name
            log.attributes.extend(attributes(record.attributes))
            if record.trace and record.span:
                log.trace_id = bytes.fromhex(record.trace)
                log.span_id = bytes.fromhex(record.span)
        return self._post(payload.SerializeToString(), len(logs), _log_result)

    def _post(self, body: bytes, count: int, result: Callable[[bytes], tuple[int, str]]) -> int:
        headers = self.request_headers()
        target = urlsplit(self.url)
        connection = HTTPSConnection if target.scheme == "https" else HTTPConnection
        client = connection(target.hostname or "", target.port, timeout=5)
        try:
            path = target.path or "/"
            if target.query:
                path += "?" + target.query
            client.request(
                "POST",
                path,
                body,
                {**headers, "Content-Type": "application/x-protobuf"},
            )
            response = client.getresponse()
            if response.status != 200:
                raise SinkError(
                    f"OTLP receiver returned HTTP {response.status}",
                    transient=response.status in {408, 429, 502, 503, 504},
                    code="receiver_auth" if response.status in (401, 403) else "receiver_http",
                    retry_after=retry_after_seconds(response.getheader("Retry-After")),
                )
            expected_bytes = response.length
            data = response.read(65537)
            if (
                len(data) > 65536
                or response.getheader("Content-Type", "").split(";")[0].strip().lower()
                != "application/x-protobuf"
            ):
                raise SinkError("Invalid OTLP response")
            if expected_bytes is not None and len(data) != expected_bytes:
                raise SinkError("Incomplete OTLP response", transient=True)
            rejected, message = result(data)
            if not 0 <= rejected <= count:
                raise SinkError("Invalid OTLP rejection count")
            if message or rejected:
                print(f"OTLP partial success: {rejected} rejected records", file=sys.stderr)
            return rejected
        except (OSError, HTTPException) as exc:
            raise SinkError(
                "OTLP receiver unavailable", transient=True, code="receiver_unavailable"
            ) from exc
        except DecodeError as exc:
            raise SinkError("Invalid OTLP response") from exc
        finally:
            client.close()


def _trace_result(data: bytes) -> tuple[int, str]:
    reply = ExportTraceServiceResponse.FromString(data).partial_success
    return reply.rejected_spans, reply.error_message


def _log_result(data: bytes) -> tuple[int, str]:
    reply = ExportLogsServiceResponse.FromString(data).partial_success
    return reply.rejected_log_records, reply.error_message


def _current(root: Path, receiver: Receiver, signal: export_policy.Signal) -> bool:
    if receiver.scope is not None:
        receiver.scope.authorize()
    options = export_policy.signal_settings(root, signal)
    return (
        options is not None
        and options.get("endpoint") == receiver.url
        and options.get("headers", {}) == receiver.headers
    )


def _trace_projection(item: ExportEvent) -> tuple[str, int, Iterator[Span]]:
    source = item.event_id.encode()
    digest = hashlib.sha256(item.sequence.to_bytes(8, "big"))
    digest.update(len(source).to_bytes(8, "big"))
    digest.update(source)
    spans = project(item.observation)
    first_batch = tuple(islice(spans, _BATCH_SIZE))
    count = 0
    for span in chain(first_batch, spans):
        count += 1
        encoded = span.SerializeToString(deterministic=True)
        digest.update(len(encoded).to_bytes(8, "big"))
        digest.update(encoded)
    # Reproject the same snapshot only when it did not fit in the retained batch.
    return (
        digest.hexdigest(),
        count,
        project(item.observation) if count > _BATCH_SIZE else iter(first_batch),
    )


def drain(root: Path, receiver: Receiver, consumer: str, *, feed: ExportFeed | None = None) -> int:
    """Bind the pending projection before sending and advance only after a response."""
    feed = current_database().exports if feed is None else feed
    if not _current(root, receiver, "telemetry") or not feed.exists(root):
        return 0
    key = hashlib.sha256((receiver.url + "\x00" + consumer).encode()).hexdigest()
    with storage_lock(root, f".factory/diagnostics/otlp-{key}.lock"):
        cursor, until = feed.checkpoint(root, key)
        if (
            cursor.sequence < 0
            or cursor.span_offset < 0
            or cursor.span_offset % _BATCH_SIZE
            or (cursor.span_offset and cursor.pending_digest is None)
        ):
            raise SinkError("Invalid telemetry cursor", code="invalid_operation")
        while cursor.sequence < until or cursor.pending_digest is not None:
            try:
                item = feed.next_event(root, cursor.sequence, until)
            except MissingObservationSource:
                raise SinkError(
                    "Telemetry event source is unavailable", code="invalid_operation"
                ) from None
            if item is None:
                if cursor.pending_digest is not None:
                    raise SinkError("Pending telemetry event is missing", code="invalid_operation")
                break
            if receiver.scope is not None and item.observation.project not in (
                None,
                receiver.scope.project,
            ):
                raise SinkError(
                    "Queued telemetry belongs to another project",
                    code="invalid_operation",
                )
            digest, count, spans = _trace_projection(item)
            if cursor.pending_digest is not None and cursor.pending_digest != digest:
                raise SinkError("Pending telemetry projection changed", code="invalid_operation")
            if cursor.span_offset >= count:
                raise SinkError(
                    "Invalid telemetry cursor or empty projection", code="invalid_operation"
                )
            for batch in batched(
                islice(spans, cursor.span_offset, None), _BATCH_SIZE, strict=False
            ):
                if not _current(root, receiver, "telemetry"):
                    return 0
                if cursor.pending_digest is None:
                    feed.save_cursor(root, key, TraceCursor(cursor.sequence, 0, digest))
                    if not _current(root, receiver, "telemetry"):
                        return 0
                rejected = receiver.send(batch)
                offset = cursor.span_offset + len(batch)
                cursor = (
                    TraceCursor(item.sequence)
                    if offset == count
                    else TraceCursor(cursor.sequence, offset, digest)
                )
                feed.save_cursor(root, key, cursor)
                if rejected:
                    return rejected
    return 0


def drain_logs(root: Path, receiver: Receiver, consumer: str, store: DiagnosticJournal) -> int:
    key = hashlib.sha256((receiver.url + "\x00" + consumer).encode()).hexdigest()
    with storage_lock(root, f".factory/diagnostics/otlp-logs-{key}.lock"):
        after, until = store.delivery_window(root, key)
        while after < until:
            rows = store.delivery_batch(root, after, until, _BATCH_SIZE)
            if not _current(root, receiver, "logs"):
                break
            # Eligible sequences are consecutive. Retention can remove a prefix between batches.
            first = rows[0][0] if rows else until + 1
            if first > after + 1:
                print(
                    f"OTLP logs: {first - after - 1} eligible records expired before delivery",
                    file=sys.stderr,
                )
                store.acknowledge(root, key, first - 1)
            if not rows:
                break
            logs = [log for _, payload in rows if (log := project_log(payload)) is not None]
            if len(logs) != len(rows):
                print(
                    f"OTLP logs: skipped {len(rows) - len(logs)} invalid records", file=sys.stderr
                )
            if not _current(root, receiver, "logs"):
                break
            rejected = receiver.send_logs(logs) if logs else 0
            after = rows[-1][0]
            store.acknowledge(root, key, after)
            if rejected:
                return rejected
    return 0


def _deliver(root: Path, traces: Receiver | None, logs: Receiver | None, consumer: str) -> int:
    # A failed trace request must still give the independent log cursor a turn.
    error: SinkError | OSError | ValueError | None = None
    rejected = 0
    if traces is not None:
        try:
            rejected = drain(root, traces, consumer)
        except (SinkError, OSError, ValueError) as exc:
            error = exc
    if logs is not None and _current(root, logs, "logs"):
        rejected += drain_logs(root, logs, consumer, current_database().diagnostics)
    if error is not None:
        raise error
    return rejected


def export(
    root: Path,
    follow: bool,
    consumer: str,
    env_file: Path | None,
    *,
    secrets: SecretReader | None = None,
    scope: export_policy.DeliveryScope | None = None,
) -> int:
    try:
        status = export_status(root, follow, consumer, env_file, secrets=secrets, scope=scope)
    except SinkError as exc:
        if exc.code != "receiver_rejected":
            print(str(exc), file=sys.stderr)
        return 1
    if status == "disabled":
        print("Factory OTLP disabled", file=sys.stderr)
    return 0


def export_status(
    root: Path,
    follow: bool,
    consumer: str,
    env_file: Path | None,
    *,
    secrets: SecretReader | None = None,
    scope: export_policy.DeliveryScope | None = None,
) -> Literal["disabled", "completed", "stopped", "interrupted"]:
    try:
        config = export_policy.active_settings(root)
    except OSError, ValueError:
        raise SinkError(
            "Invalid telemetry configuration in .factory/factory.yaml",
            code="invalid_telemetry_config",
        ) from None
    if not config:
        return "disabled"
    handler = initialize(root, "telemetry.export")
    failed = True
    try:
        if env_file is None:
            default = relative(export_policy.settings_directory(root), ".env")
            env_file = default if default.is_file() else None
        env = settings(env_file)
        provider = EnvironmentSecretReader(env) if secrets is None else secrets
        service = env.get("OTEL_SERVICE_NAME") or "overfactory"
        backoff = 1
        while config:
            trace_options = config.get("telemetry")
            log_options = config.get("logs")
            traces = (
                Receiver(
                    trace_options["endpoint"],
                    trace_options.get("headers", {}),
                    service,
                    provider,
                    scope,
                )
                if trace_options
                else None
            )
            logs = (
                Receiver(
                    log_options["endpoint"],
                    log_options.get("headers", {}),
                    service,
                    provider,
                    scope,
                )
                if log_options
                else None
            )
            try:
                rejected = _deliver(root, traces, logs, consumer)
                if rejected:
                    raise SinkError(
                        f"OTLP receiver rejected {rejected} records",
                        code="receiver_rejected",
                    )
                if not follow:
                    failed = False
                    event("operation_completed")
                    return "completed"
                backoff = 1
                delay = 1.0
            except SinkError as exc:
                if not follow or not exc.transient:
                    raise
                if backoff == 1:
                    event("export_retry", error_code=exc.code)
                print(str(exc), file=sys.stderr)
                backoff = min(backoff * 2, 60)
                delay = max(exc.retry_after or 0.0, random.uniform(backoff / 2, backoff))
            # Recheck opt-out during long receiver-specified delays.
            while delay > 60:
                time.sleep(60)
                delay -= 60
                if not export_policy.active_settings(root):
                    break
            else:
                time.sleep(delay)
            config = export_policy.active_settings(root)
        failed = False
        return "stopped"
    except (OSError, ValueError, SinkError) as exc:
        event(
            "operation_failed",
            error_code=exc.code if isinstance(exc, SinkError) else error_code(exc),
        )
        if isinstance(exc, SinkError):
            raise
        if isinstance(exc, MissingSecret):
            raise SinkError(
                f"Missing telemetry credential: {exc.args[0]}",
                code="missing_telemetry_credential",
            ) from None
        # The receiver URL, headers and persisted source records may contain secrets.
        raise SinkError(
            "OTLP export failed. Check the receiver configuration, access and workflow database.",
            code="telemetry_export_failed",
        ) from None
    except KeyboardInterrupt:
        failed = False
        return "interrupted"
    except BaseException as exc:
        event("operation_failed", error_code=error_code(exc))
        raise
    finally:
        finish(handler, failed=failed)
