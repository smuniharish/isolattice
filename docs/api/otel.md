# OpenTelemetry metrics and tracing

This optional module is available with the `otel` extra from a
[source checkout](../getting-started/installation.md). It records lifecycle
event counts, execution durations and sandbox lifetimes through an
application-provided OpenTelemetry meter, and sandbox and execution spans through an
application-provided tracer. Configure the providers and exporters in the
application; combine both sinks with `FanOutEventSink`.

::: isolattice.otel.OpenTelemetryMetricsEventSink

::: isolattice.otel.OpenTelemetryTracingEventSink
