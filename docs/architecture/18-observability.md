# 18. Observability

## Model

The runtime reports lifecycle transitions as `SandboxEvent` values to one `EventSink`
per `Sandbox`. Workload output never flows through events; it is available only
through `ExecutionHandle.output()` and `ExecutionResult`.

![Lifecycle events flow to a sink, workload output to its owner](../assets/diagrams/event-flow.png)

## Events

```text
SandboxEvent(kind: EventKind, sandbox_id: str, backend: str,
             execution_id: str | None = None,
             detail: Mapping[str, str | int | float | bool | None] = {},
             timestamp: datetime = now(UTC))
  is_warning -> bool
```

| `EventKind` | Value | Detail | Warning |
| --- | --- | --- | --- |
| `SANDBOX_CREATED` | `sandbox.created` | | |
| `SANDBOX_CLOSED` | `sandbox.closed` | | |
| `SANDBOX_CLEANUP_FAILED` | `sandbox.cleanup-failed` | `failures` | Yes |
| `EXECUTION_STARTED` | `execution.started` | `restored` for restores | |
| `EXECUTION_FINISHED` | `execution.finished` | `exit_code` | |
| `EXECUTION_FAILED` | `execution.failed` | `error` (exception type) | |
| `EXECUTION_PAUSED` | `execution.paused` | | |
| `EXECUTION_RESUMED` | `execution.resumed` | | |
| `EXECUTION_RESTARTING` | `execution.restarting` | `restart`, `exit_code`, `timed_out`, `delay_ms` | |
| `TERMINATION_UNKNOWN` | `termination.unknown` | `phase` | Yes |
| `LATE_CLEANUP_FINISHED` | `late-cleanup.finished` | `released` | Yes |
| `LATE_CLEANUP_FAILED` | `late-cleanup.failed` | `error` (exception type) | Yes |
| `ARTIFACT_PUBLISHED` | `artifact.published` | `key`, `artifact_kind`, `size` | |
| `ARTIFACT_RESTORED` | `artifact.restored` | `key`, `artifact_kind`, `size` | |

Detail values are scalars. Events never contain argv, environment values, stdin,
output or exception messages.

## Sinks

```text
class EventSink(ABC):
    emit(event: SandboxEvent) -> None      # synchronous, on the event loop
LoggingEventSinkConfiguration(logger: logging.Logger | None = None)
LoggingEventSink(configuration: LoggingEventSinkConfiguration | None = None, /)
OpenTelemetryMetricsEventSink(configuration: OpenTelemetryMetricsConfiguration, /)
OpenTelemetryMetricsConfiguration(meter: opentelemetry.metrics.Meter,
                                  counter_name="isolattice.lifecycle.events",
                                  duration_name="isolattice.execution.duration",
                                  lifetime_name="isolattice.sandbox.lifetime",
                                  max_tracked=10_000)
OpenTelemetryTracingEventSink(configuration: OpenTelemetryTracingConfiguration, /)
OpenTelemetryTracingConfiguration(tracer: opentelemetry.trace.Tracer,
                                  max_tracked=10_000)
```

- `emit` runs on the event loop and must not block. A sink that exports should
  buffer and ship from its own task or thread.
- `LoggingEventSink` is the default. It logs warnings at `WARNING` and other events at
  `INFO`, with the event in the `isolattice_event` extra.
- `OpenTelemetryMetricsEventSink` is available from the optional `otel` extra and
  records one counter measurement per lifecycle event. Its only attribute is the
  finite `isolattice.event.kind`; it omits identifiers, event details and workload data.
  It also records each execution's duration in seconds, from `execution.started` to
  `execution.finished` or `execution.failed`, with the single attribute
  `isolattice.execution.outcome` (`finished` or `failed`), and each sandbox's
  lifetime with no attributes. At most `max_tracked` start times are kept; the oldest
  is forgotten first and its duration is not recorded.
- `OpenTelemetryTracingEventSink` makes each instance an `isolattice.sandbox` span and
  each execution a child `isolattice.execution` span, timed by the event timestamps.
  Spans carry the backend name and the random sandbox and execution IDs; other events
  become span events named by their kind, without details. A failed execution records
  its exception class as `error.type` and an error status, as do
  `termination.unknown`, `sandbox.cleanup-failed` and `late-cleanup.failed`. At most
  `max_tracked` spans stay open; the oldest is ended with an error status.
- The application owns the meter provider, readers and exporters. The sink does not
  perform network I/O; use an SDK reader/exporter configured by the application.
- An exception from a sink is logged and suppressed; observability never changes a
  lifecycle outcome.

```text
FanOutEventSinkConfiguration(sinks: Sequence[EventSink])   # nonempty
FanOutEventSink(configuration: FanOutEventSinkConfiguration, /)
RecordingEventSinkConfiguration(capacity: int = 1000)
RecordingEventSink(configuration: RecordingEventSinkConfiguration | None = None, /)  # events, evicted, clear()
RedactingEventSinkConfiguration(sink: EventSink, redactor: Redactor)
RedactingEventSink(configuration: RedactingEventSinkConfiguration, /)
AuditLogConfiguration(path, key: bytes | None = None,
                      max_queued: int = 1024, fsync: bool = True)
AuditLogEventSink(configuration: AuditLogConfiguration, /)  # async context manager
AuditLogVerification(path, key: bytes | None = None)
verify_audit_log(request: AuditLogVerification, /) -> AuditLogSummary  # async
```

- `AuditLogEventSink` is single-writer. Each JSON Lines record carries `seq`, `prev`
  and `digest` (SHA-256, or HMAC-SHA256 with a key of at least 32 bytes). Opening
  an existing log verifies and continues its chain. A full queue becomes an
  `audit.gap` record with the dropped count; a write failure raises
  `AuditLogError` from the next `emit` and from exit.
- Trailing-record removal is only detectable against an externally stored
  `last_digest`. A torn final line fails verification.

## Redaction

`Redactor` is an extension point (`abc.ABC`) declaring `max_match` and
`spans(request: RedactionRequest, /)` (contract version 4); `redact()` takes the
same `RedactionRequest(data, truncated=False)`, and
`redact_output(OutputRedactionRequest(chunks))` redacts an output stream. The
replacement bytes come from an optional `RedactorConfiguration(replacement)`. `SecretRedactor` replaces literal
values (and a trailing partial value at a capture truncation point) and
`RegexRedactor` replaces bounded-length pattern matches; they take
`SecretRedactorConfiguration` and `RegexRedactorConfiguration`. Configurations
holding secrets or HMAC keys exclude them from `repr()`. `redact_output` holds back `max_match - 1` bytes per
stream, so streamed and whole-buffer redaction agree. Redaction is a hygiene
control for logs and responses, not a confidentiality boundary.

## Diagnostics

`Sandbox.diagnostics()` is a synchronous snapshot (`SandboxDiagnostics`) of the
owner state, backend, package version and, per tracked instance, its state, active
executions, pending late cleanups, unobserved failures and cleanup failures.
`healthy` is true when the owner is open or closed and no instance is failed or
reports any pending cleanup, unobserved failure or cleanup failure.

## Reports

`TerminationReport`, `BackendReport` and `ArtifactManifest` are the evidence for
individual operations and are returned to the caller.

## Resource usage

`ExecutionHandle.usage()` reads the boundary's current `ResourceUsage` on demand:
current and peak memory, CPU seconds and process count where the backend reports
them, with `observed_at`. Unreported fields stay `None`; backends without usage
raise `SandboxCapabilityError`. Usage is a sample, not a metric stream; callers
export it through their own telemetry.

## Exporters

The optional `otel` extra provides the lifecycle event counter, duration and
lifetime metrics and sandbox/execution tracing as `EventSink` adapters. Other
pipelines are built as an `EventSink`. See the
[events reference](../reference/events.md) and the
[operations observability guide](../operations/observability.md).
