# Events

The runtime reports lifecycle transitions to one `EventSink`. The default is
`LoggingEventSink`; subclass `EventSink` to forward events to metrics, tracing
or an audit log. Event payloads never contain workload output, environment
values or credentials.

::: isolattice.SandboxEvent

::: isolattice.EventKind

::: isolattice.EventSink

::: isolattice.LoggingEventSink

::: isolattice.LoggingEventSinkConfiguration

The optional OpenTelemetry metrics adapter is documented at
[OpenTelemetry metrics](otel.md). Fan-out, bounded retention, redaction and the
tamper-evident audit log are documented at
[audit, redaction and diagnostics](observability.md).
