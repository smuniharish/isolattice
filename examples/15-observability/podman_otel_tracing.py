"""Trace sandbox executions and record their durations with OpenTelemetry."""

from __future__ import annotations

import argparse
import asyncio

from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import Histogram, InMemoryMetricReader
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import StatusCode

from isolattice import (
    ExecutionRequest,
    FanOutEventSink,
    FanOutEventSinkConfiguration,
    PodmanBackend,
    PodmanBackendConfiguration,
    Sandbox,
    SandboxConfiguration,
    SandboxCreateRequest,
    SandboxPolicy,
    SandboxTimeoutError,
)
from isolattice.otel import (
    OpenTelemetryMetricsConfiguration,
    OpenTelemetryMetricsEventSink,
    OpenTelemetryTracingConfiguration,
    OpenTelemetryTracingEventSink,
)


def duration_counts(reader: InMemoryMetricReader) -> dict[str, int]:
    """Return how many execution durations were recorded per outcome."""
    data = reader.get_metrics_data()
    if data is None:
        raise RuntimeError("OpenTelemetry did not return metrics data")
    counts: dict[str, int] = {}
    for resource_metrics in data.resource_metrics:
        for scope_metrics in resource_metrics.scope_metrics:
            for metric in scope_metrics.metrics:
                if metric.name != "isolattice.execution.duration":
                    continue
                if not isinstance(metric.data, Histogram):
                    raise RuntimeError("the execution duration is not a histogram")
                for point in metric.data.data_points:
                    outcome = (point.attributes or {}).get("isolattice.execution.outcome")
                    if not isinstance(outcome, str) or point.sum <= 0:
                        raise RuntimeError("an execution duration is malformed")
                    counts[outcome] = point.count
    return counts


async def main(connection: str, image: str, allow_rootful: bool = False) -> None:
    exporter = InMemorySpanExporter()
    tracer_provider = TracerProvider()
    tracer_provider.add_span_processor(SimpleSpanProcessor(exporter))
    reader = InMemoryMetricReader()
    meter_provider = MeterProvider(metric_readers=[reader])
    sink = FanOutEventSink(
        FanOutEventSinkConfiguration(
            (
                OpenTelemetryTracingEventSink(
                    OpenTelemetryTracingConfiguration(
                        tracer_provider.get_tracer("isolattice.example")
                    )
                ),
                OpenTelemetryMetricsEventSink(
                    OpenTelemetryMetricsConfiguration(
                        meter_provider.get_meter("isolattice.example")
                    )
                ),
            )
        )
    )
    backend = PodmanBackend(
        PodmanBackendConfiguration(connection=connection, image=image, allow_rootful=allow_rootful)
    )
    try:
        async with (
            Sandbox(SandboxConfiguration(backend=backend, event_sink=sink)) as sandbox,
            await sandbox.create(SandboxCreateRequest(policy=SandboxPolicy())) as instance,
        ):
            await instance.run(ExecutionRequest(argv=("/bin/sh", "-c", "echo token=s3cr3t")))
            try:
                await instance.run(ExecutionRequest(argv=("/bin/sleep", "30"), timeout=2))
            except SandboxTimeoutError:
                pass
            else:
                raise RuntimeError("the slow execution did not time out")
        spans = exporter.get_finished_spans()
        names = sorted(span.name for span in spans)
        if names != ["isolattice.execution", "isolattice.execution", "isolattice.sandbox"]:
            raise RuntimeError(f"unexpected spans: {names}")
        (root,) = (span for span in spans if span.name == "isolattice.sandbox")
        if root.context is None:
            raise RuntimeError("sandbox span has no context")
        root_id = root.context.span_id
        children = [span for span in spans if span.name == "isolattice.execution"]
        nested = all(
            span.parent is not None and span.parent.span_id == root_id for span in children
        )
        failed = [span for span in children if span.status.status_code is StatusCode.ERROR]
        if len(failed) != 1 or failed[0].attributes is None:
            raise RuntimeError("expected exactly one failed execution span with attributes")
        exported = "".join(span.to_json() for span in spans)
        print("Spans:", ", ".join(names))
        print("Execution spans nested under the sandbox span:", nested)
        print("Timed-out execution span error type:", failed[0].attributes["error.type"])
        print("Execution durations by outcome:", dict(sorted(duration_counts(reader).items())))
        print("Workload output or argv exported:", "s3cr3t" in exported or "sleep" in exported)
    finally:
        tracer_provider.shutdown()
        meter_provider.shutdown()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--connection", required=True)
    parser.add_argument("--image", required=True, help="Local image containing /bin/sh")
    parser.add_argument(
        "--allow-rootful", action="store_true", help="Explicit privileged-engine opt-in"
    )
    arguments = parser.parse_args()
    asyncio.run(main(arguments.connection, arguments.image, arguments.allow_rootful))
