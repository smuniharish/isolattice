# OpenTelemetry metrics and tracing

This optional module is available with `pip install "isolattice[otel]"`. It
records lifecycle event counts, execution durations and sandbox lifetimes through an
application-provided OpenTelemetry meter, and sandbox and execution spans through an
application-provided tracer. Configure the providers and exporters in the
application; combine both sinks with `FanOutEventSink`.

::: isolattice.otel.OpenTelemetryMetricsEventSink

::: isolattice.otel.OpenTelemetryTracingEventSink
