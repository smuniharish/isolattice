"""Count sandbox lifecycle events with the OpenTelemetry Metrics API."""

from __future__ import annotations

import argparse
import asyncio

from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader, Sum

from isolattice import (
    ExecutionRequest,
    PodmanBackend,
    PodmanBackendConfiguration,
    Sandbox,
    SandboxConfiguration,
    SandboxCreateRequest,
    SandboxPolicy,
)
from isolattice.otel import OpenTelemetryMetricsConfiguration, OpenTelemetryMetricsEventSink

_METRIC_NAME = "isolattice.lifecycle.events"
_EVENT_ATTRIBUTE = "isolattice.event.kind"


def event_counts(reader: InMemoryMetricReader) -> dict[str, int]:
    """Return lifecycle counts from the in-memory OpenTelemetry reader."""
    data = reader.get_metrics_data()
    if data is None:
        raise RuntimeError("OpenTelemetry did not return metrics data")
    counts: dict[str, int] = {}
    for resource_metrics in data.resource_metrics:
        for scope_metrics in resource_metrics.scope_metrics:
            for metric in scope_metrics.metrics:
                if metric.name != _METRIC_NAME:
                    continue
                if not isinstance(metric.data, Sum):
                    raise RuntimeError("OpenTelemetry lifecycle counter has an invalid data type")
                for point in metric.data.data_points:
                    attributes = point.attributes
                    if attributes is None or set(attributes) != {_EVENT_ATTRIBUTE}:
                        raise RuntimeError("OpenTelemetry event metric has unexpected attributes")
                    kind = attributes.get(_EVENT_ATTRIBUTE)
                    if not isinstance(kind, str):
                        raise RuntimeError("OpenTelemetry event metric has no event kind")
                    counts[kind] = int(point.value)
    if not counts:
        raise RuntimeError("OpenTelemetry lifecycle counter has no measurements")
    return counts


async def main(connection: str, image: str, allow_rootful: bool = False) -> None:
    reader = InMemoryMetricReader()
    provider = MeterProvider(metric_readers=[reader])
    sink = OpenTelemetryMetricsEventSink(
        OpenTelemetryMetricsConfiguration(provider.get_meter("isolattice.example"))
    )
    backend = PodmanBackend(
        PodmanBackendConfiguration(connection=connection, image=image, allow_rootful=allow_rootful)
    )
    try:
        async with (
            Sandbox(SandboxConfiguration(backend=backend, event_sink=sink)) as sandbox,
            await sandbox.create(SandboxCreateRequest(policy=SandboxPolicy())) as instance,
        ):
            result = await instance.run(ExecutionRequest(argv=("/bin/sh", "-c", "echo observed")))
            if result.exit_code != 0:
                raise RuntimeError("the observed execution failed")
        counts = event_counts(reader)
        expected = {
            "sandbox.created",
            "execution.started",
            "execution.finished",
            "sandbox.closed",
        }
        if set(counts) != expected or sum(counts.values()) != len(expected):
            raise RuntimeError(f"unexpected lifecycle event counts: {counts}")
        print("Lifecycle event count:", sum(counts.values()))
        print("Only event-kind metric attributes:", True)
    finally:
        provider.shutdown()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--connection", required=True)
    parser.add_argument("--image", required=True, help="Local image containing /bin/sh")
    parser.add_argument(
        "--allow-rootful", action="store_true", help="Explicit privileged-engine opt-in"
    )
    arguments = parser.parse_args()
    asyncio.run(main(arguments.connection, arguments.image, arguments.allow_rootful))
