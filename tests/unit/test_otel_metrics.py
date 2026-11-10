"""Tests for the optional OpenTelemetry metrics integration."""

from __future__ import annotations

import pytest
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader, Sum

from isolattice import EventKind, SandboxEvent
from isolattice.otel import OpenTelemetryMetricsEventSink


def test_event_sink_records_low_cardinality_event_counts() -> None:
    reader = InMemoryMetricReader()
    provider = MeterProvider(metric_readers=[reader])
    sink = OpenTelemetryMetricsEventSink(provider.get_meter("isolattice.tests"))

    sink.emit(
        SandboxEvent(
            kind=EventKind.EXECUTION_FINISHED,
            sandbox_id="sandbox-secret-id",
            execution_id="execution-secret-id",
            backend="custom-backend",
            detail={"artifact_key": "sensitive-key"},
        )
    )

    data = reader.get_metrics_data()
    assert data is not None
    (resource_metrics,) = data.resource_metrics
    (scope_metrics,) = resource_metrics.scope_metrics
    (metric,) = scope_metrics.metrics
    assert isinstance(metric.data, Sum)
    (point,) = metric.data.data_points
    assert metric.name == "isolattice.lifecycle.events"
    assert metric.unit == "{event}"
    assert point.value == 1
    assert point.attributes == {"isolattice.event.kind": "execution.finished"}
    provider.shutdown()


def test_event_sink_accepts_a_custom_counter_name() -> None:
    provider = MeterProvider()
    sink = OpenTelemetryMetricsEventSink(
        provider.get_meter("isolattice.tests"), counter_name="service.sandbox.events"
    )

    sink.emit(SandboxEvent(kind=EventKind.SANDBOX_CREATED, sandbox_id="s", backend="podman"))

    provider.shutdown()


def test_event_sink_rejects_an_invalid_meter() -> None:
    with pytest.raises(TypeError, match="meter"):
        OpenTelemetryMetricsEventSink(object())  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("counter_name", "error"),
    [("", ValueError), (None, TypeError)],
)
def test_event_sink_rejects_an_invalid_counter_name(
    counter_name: object, error: type[Exception]
) -> None:
    provider = MeterProvider()
    try:
        with pytest.raises(error, match="counter_name"):
            OpenTelemetryMetricsEventSink(
                provider.get_meter("isolattice.tests"),
                counter_name=counter_name,  # type: ignore[arg-type]
            )
    finally:
        provider.shutdown()
