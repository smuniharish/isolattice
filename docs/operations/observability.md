# Observability

Isolattice reports lifecycle events through an `EventSink`. Pass one to
`Sandbox`:

```python
import logging

from isolattice import LoggingEventSink, Sandbox, SandboxConfiguration

logging.basicConfig(level=logging.INFO)
sandbox = Sandbox(SandboxConfiguration(backend=backend, event_sink=LoggingEventSink()))
```

`LoggingEventSink` writes to the `isolattice` logger, or a logger you pass. It
logs cleanup concerns at `WARNING` and everything else at `INFO`. The event
object is attached as `record.isolattice_event` for structured handlers.

## Events

| Event | When |
| --- | --- |
| `SANDBOX_CREATED`, `SANDBOX_CLOSED` | An instance is created or closed. |
| `SANDBOX_CLEANUP_FAILED` | Closing an instance failed. |
| `EXECUTION_STARTED`, `EXECUTION_FINISHED`, `EXECUTION_FAILED` | An execution starts, finishes or fails. |
| `EXECUTION_PAUSED`, `EXECUTION_RESUMED` | An execution was frozen or resumed. |
| `EXECUTION_RESTARTING` | `run_supervised()` is about to restart a verified failed attempt. |
| `TERMINATION_UNKNOWN` | Termination could not be verified within the deadline. |
| `LATE_CLEANUP_FINISHED`, `LATE_CLEANUP_FAILED` | Cleanup that continued after its deadline ended. |
| `ARTIFACT_PUBLISHED`, `ARTIFACT_RESTORED` | A snapshot or checkpoint was stored or restored. |

Each `SandboxEvent` has `kind`, `sandbox_id`, `backend`, `execution_id`,
`timestamp` and a small `detail` mapping of scalar values.
`event.is_warning` is true for the cleanup concerns. Events never contain argv,
environment values, stdin or output, so they are safe to forward to shared
telemetry.

## Your own sink

Subclass `EventSink` to export events to metrics, tracing or a queue:

```python
from isolattice import EventSink, SandboxEvent


class CountingSink(EventSink):
    def __init__(self) -> None:
        self.counts: dict[str, int] = {}

    def emit(self, event: SandboxEvent) -> None:
        self.counts[event.kind.value] = self.counts.get(event.kind.value, 0) + 1
```

`emit` is called synchronously on the event loop. It must not block: buffer
events and export them from a separate task. If a sink raises, Isolattice logs
and suppresses the exception, so telemetry never interrupts cleanup.

## OpenTelemetry metrics

Install the optional extra and pass a meter from the application's provider:

```shell
python -m pip install "isolattice[otel]"
```

```python
from opentelemetry import metrics

from isolattice.otel import (
    OpenTelemetryMetricsConfiguration,
    OpenTelemetryMetricsEventSink,
)

event_sink = OpenTelemetryMetricsEventSink(
    OpenTelemetryMetricsConfiguration(metrics.get_meter("my-service.isolattice"))
)
sandbox = Sandbox(SandboxConfiguration(backend=backend, event_sink=event_sink))
```

Configure the OpenTelemetry SDK provider, metric reader and exporter in the
application. The adapter records a counter named
`isolattice.lifecycle.events`, with `isolattice.event.kind` as its sole attribute.
The event-kind domain is finite; sandbox IDs, execution IDs, event details,
artifact keys and workload data are not included. It counts events only; it does
not create spans or provide an audit log. For a tamper-evident audit log, bounded
in-memory retention, redaction and diagnostics, see
[audit, redaction and diagnostics](../api/observability.md). See the
[OpenTelemetry API reference](../api/otel.md) and
[observability architecture](../architecture/18-observability.md).
