---
category: 15
status: runnable
---

# 15 Observability

Structured lifecycle events delivered to an `EventSink`. The optional
`isolattice[otel]` extra includes built-in OpenTelemetry adapters that count event
kinds, record execution durations and trace sandboxes and executions; configure the
meter and tracer providers and exporters in your application.
The built-in audit log, retention, redaction and diagnostics need no extra.

| Script | What it shows | Engine |
| --- | --- | --- |
| [`podman_event_sink.py`](https://github.com/smuniharish/isolattice/blob/main/examples/15-observability/podman_event_sink.py) | A custom `EventSink` that queues events without blocking and exports them as JSON Lines from a background task | Rootless Podman |
| [`podman_otel_metrics.py`](https://github.com/smuniharish/isolattice/blob/main/examples/15-observability/podman_otel_metrics.py) | OpenTelemetry lifecycle event counts with only a fixed event-kind attribute | Rootless Podman |
| [`podman_otel_tracing.py`](https://github.com/smuniharish/isolattice/blob/main/examples/15-observability/podman_otel_tracing.py) | OpenTelemetry sandbox and execution spans plus execution-duration histograms, including a timed-out execution, without exporting argv or output | Rootless Podman |
| [`podman_audit_log.py`](https://github.com/smuniharish/isolattice/blob/main/examples/15-observability/podman_audit_log.py) | A hash-chained, HMAC-keyed audit log verified after the run, bounded in-memory retention, secret redaction of streamed and captured output, and runtime diagnostics | Rootless Podman |

What the API provides:

- `Sandbox(event_sink=...)` delivers `SandboxEvent` values to an `EventSink`. The
  default is `LoggingEventSink(logger=None)`, which writes to standard `logging`.
- `EventKind` covers `SANDBOX_CREATED`, `SANDBOX_CLOSED`, `SANDBOX_CLEANUP_FAILED`,
  `EXECUTION_STARTED`, `EXECUTION_FINISHED`, `EXECUTION_FAILED`,
  `EXECUTION_PAUSED`, `EXECUTION_RESUMED`,
  `TERMINATION_UNKNOWN`, `LATE_CLEANUP_FINISHED`, `LATE_CLEANUP_FAILED`,
  `ARTIFACT_PUBLISHED` and `ARTIFACT_RESTORED`.
- Every `ExecutionResult` carries a `TerminationReport`, and
  `SandboxInstance.pending_late_cleanups` exposes cleanup still in progress.
- `OpenTelemetryMetricsEventSink` records one counter measurement per event. It
  does not export sandbox or execution IDs, event details or workload data. It also
  records execution durations by outcome and sandbox lifetimes.
- `OpenTelemetryTracingEventSink` turns each instance and execution into nested spans
  that carry only the backend and random IDs, with an error status on failure.
- `AuditLogEventSink` appends tamper-evident records, and `verify_audit_log` checks
  them. `RecordingEventSink` keeps the newest events up to a capacity,
  `FanOutEventSink` forwards to several sinks and `RedactingEventSink` redacts
  detail strings.
- `SecretRedactor` and `RegexRedactor` redact `ExecutionResult` output and output
  streams, including values split across chunks. `Sandbox.diagnostics()` reports
  runtime state without workload data.

## Prerequisites

- Python 3.12+, a synced checkout with the `otel` extra (`uv sync --extra otel`).
- An explicit Podman connection (rootless by default; `--allow-rootful` for an
  explicitly chosen rootful engine) and an already-local image containing `/bin/sh`.

## Run

```shell
uv run python examples/15-observability/podman_event_sink.py --connection podman-machine-default --image docker.io/library/alpine:3.22
uv run --extra otel python examples/15-observability/podman_otel_metrics.py --connection podman-machine-default --image docker.io/library/alpine:3.22
uv run --extra otel python examples/15-observability/podman_otel_tracing.py --connection podman-machine-default --image docker.io/library/alpine:3.22
uv run python examples/15-observability/podman_audit_log.py --connection podman-machine-default --image docker.io/library/alpine:3.22
```

## Expected output

```text
Event: sandbox.created
Event: execution.started
Event: execution.finished
Event: sandbox.closed
Exported events: 4
Workload output in events: False
```

The OpenTelemetry example reports:

```text
Lifecycle event count: 4
Only event-kind metric attributes: True
```

The tracing example reports:

```text
Spans: isolattice.execution, isolattice.execution, isolattice.sandbox
Execution spans nested under the sandbox span: True
Timed-out execution span error type: SandboxTimeoutError
Execution durations by outcome: {'failed': 1, 'finished': 1}
Workload output or argv exported: False
```

The audit example reports:

```text
Active instances: 1
Streamed output: token=[REDACTED]
Captured output: token=[REDACTED]
Healthy after close: True
Verified audit records: 4
Recorded event kinds: ['sandbox.created', 'execution.started', 'execution.finished', 'sandbox.closed']
Token in audit log: False
```

## Acceptance

- One execution produces `sandbox.created`, `execution.started`,
  `execution.finished` and `sandbox.closed`, in order.
- The exported records contain none of the workload's output.
- The OpenTelemetry counter has one measurement for each lifecycle event and only
  the bounded event-kind attribute.
- Both execution spans are children of the sandbox span, the timed-out one has an
  error status, and one duration is recorded per outcome; no span contains the
  workload's argv or output.
- No event is dropped by the bounded queue.
- The audit log verifies with its key, and neither it nor the redacted output
  contains the workload's token.
- [`tests/integration/test_podman_backend.py`](https://github.com/smuniharish/isolattice/blob/main/tests/integration/test_podman_backend.py)
  runs the script.

## Cleanup

Closing the instance removes its owned container. The JSON Lines exporter task is
stopped after the sandbox closes; the OpenTelemetry examples use an in-memory reader
and span exporter, and shut their providers down before exiting.
Both examples release their telemetry resources before exiting.

## Security

- Containers share the host kernel; kernel or engine exploits are out of scope.
- Events carry lifecycle metadata only: no argv, environment values, input or output.
- The metrics adapter exports only finite event-kind and outcome labels, preventing
  IDs, artifact keys or workload data from becoming metric dimensions.
- Spans include the random sandbox and execution IDs for correlation, never event
  details, argv, environment or output. The application's exporter decides where
  they go.
- `emit` is synchronous and runs on the event loop, so keep it fast: queue the event
  and export it elsewhere, as this example does. A sink that raises is logged and
  ignored, so it cannot stop termination or cleanup.
- Events are delivered in process. `AuditLogEventSink` makes them durable and
  tamper-evident, but an attacker who holds the HMAC key, or can rewrite an
  unkeyed log, can forge it. Keep a copy of the last digest elsewhere to detect
  removal of trailing records.
- Redaction removes exact or pattern matches only; encoded or transformed secrets
  pass through. It protects logs and responses, not the workload's own access.

See [observability](https://isolattice.readthedocs.io/en/latest/operations/observability/),
the [event reference](https://isolattice.readthedocs.io/en/latest/reference/events/) and
the [events API](https://isolattice.readthedocs.io/en/latest/api/events/) and
[OpenTelemetry API](https://isolattice.readthedocs.io/en/latest/api/otel/).
