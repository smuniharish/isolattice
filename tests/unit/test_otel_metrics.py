"""Tests for the optional OpenTelemetry metrics and tracing integrations."""

from __future__ import annotations

import datetime

import pytest
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import (
    Histogram,
    HistogramDataPoint,
    InMemoryMetricReader,
    Sum,
)
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import StatusCode

from isolattice import EventKind, SandboxEvent
from isolattice.otel import (
    OpenTelemetryMetricsConfiguration,
    OpenTelemetryMetricsEventSink,
    OpenTelemetryTracingConfiguration,
    OpenTelemetryTracingEventSink,
)


def _attributes(item: object) -> dict[str, object]:
    attributes = getattr(item, "attributes", None)
    assert attributes is not None
    return dict(attributes)


def _ids(span: ReadableSpan) -> tuple[int, int]:
    assert span.context is not None
    return span.context.trace_id, span.context.span_id


def _duration(span: ReadableSpan) -> int:
    assert span.start_time is not None
    assert span.end_time is not None
    return span.end_time - span.start_time


def test_event_sink_records_low_cardinality_event_counts() -> None:
    reader = InMemoryMetricReader()
    provider = MeterProvider(metric_readers=[reader])
    sink = OpenTelemetryMetricsEventSink(
        OpenTelemetryMetricsConfiguration(provider.get_meter("isolattice.tests"))
    )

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
        OpenTelemetryMetricsConfiguration(
            provider.get_meter("isolattice.tests"), counter_name="service.sandbox.events"
        )
    )

    sink.emit(SandboxEvent(kind=EventKind.SANDBOX_CREATED, sandbox_id="s", backend="podman"))

    provider.shutdown()


def test_event_sink_rejects_an_invalid_meter() -> None:
    with pytest.raises(TypeError, match="meter"):
        OpenTelemetryMetricsEventSink(OpenTelemetryMetricsConfiguration(object()))  # type: ignore[arg-type]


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
                OpenTelemetryMetricsConfiguration(
                    provider.get_meter("isolattice.tests"),
                    counter_name=counter_name,  # type: ignore[arg-type]
                )
            )
    finally:
        provider.shutdown()


def _event(
    kind: EventKind,
    seconds: float,
    *,
    execution_id: str | None = None,
    sandbox_id: str = "sandbox-1",
    **detail: str,
) -> SandboxEvent:
    return SandboxEvent(
        kind=kind,
        sandbox_id=sandbox_id,
        backend="podman",
        execution_id=execution_id,
        detail=detail,
        timestamp=_EPOCH + datetime.timedelta(seconds=seconds),
    )


_EPOCH = datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)


def _histograms(reader: InMemoryMetricReader) -> dict[str, list[HistogramDataPoint]]:
    data = reader.get_metrics_data()
    assert data is not None
    return {
        metric.name: list(metric.data.data_points)
        for resource in data.resource_metrics
        for scope in resource.scope_metrics
        for metric in scope.metrics
        if isinstance(metric.data, Histogram)
    }


def test_metrics_record_execution_duration_by_outcome_and_sandbox_lifetime() -> None:
    reader = InMemoryMetricReader()
    provider = MeterProvider(metric_readers=[reader])
    sink = OpenTelemetryMetricsEventSink(
        OpenTelemetryMetricsConfiguration(provider.get_meter("isolattice.tests"))
    )

    sink.emit(_event(EventKind.SANDBOX_CREATED, 0))
    sink.emit(_event(EventKind.EXECUTION_STARTED, 1, execution_id="a"))
    sink.emit(_event(EventKind.EXECUTION_STARTED, 1, execution_id="b"))
    sink.emit(_event(EventKind.EXECUTION_FINISHED, 3.5, execution_id="a"))
    sink.emit(_event(EventKind.EXECUTION_FAILED, 2, execution_id="b", error="SandboxTimeoutError"))
    sink.emit(_event(EventKind.EXECUTION_FINISHED, 9, execution_id="never-started"))
    sink.emit(_event(EventKind.SANDBOX_CLOSED, 10))

    histograms = _histograms(reader)
    durations = {
        _attributes(point)["isolattice.execution.outcome"]: point.sum
        for point in histograms["isolattice.execution.duration"]
    }
    assert durations == {"finished": 2.5, "failed": 1.0}
    for point in histograms["isolattice.execution.duration"]:
        assert set(_attributes(point)) == {"isolattice.execution.outcome"}
    (lifetime,) = histograms["isolattice.sandbox.lifetime"]
    assert (lifetime.count, lifetime.sum, _attributes(lifetime)) == (1, 10.0, {})
    provider.shutdown()


def test_metrics_forget_the_oldest_start_beyond_the_tracking_bound() -> None:
    reader = InMemoryMetricReader()
    provider = MeterProvider(metric_readers=[reader])
    sink = OpenTelemetryMetricsEventSink(
        OpenTelemetryMetricsConfiguration(provider.get_meter("isolattice.tests"), max_tracked=1)
    )

    sink.emit(_event(EventKind.EXECUTION_STARTED, 0, execution_id="old"))
    sink.emit(_event(EventKind.EXECUTION_STARTED, 1, execution_id="new"))
    sink.emit(_event(EventKind.EXECUTION_FINISHED, 2, execution_id="old"))
    sink.emit(_event(EventKind.EXECUTION_FINISHED, 4, execution_id="new"))

    (point,) = _histograms(reader)["isolattice.execution.duration"]
    assert (point.count, point.sum) == (1, 3.0)
    provider.shutdown()


@pytest.mark.parametrize(
    ("argument", "value", "error"),
    [
        ("duration_name", "", ValueError),
        ("lifetime_name", 1, TypeError),
        ("max_tracked", 0, ValueError),
        ("max_tracked", True, ValueError),
    ],
)
def test_metrics_reject_invalid_options(
    argument: str, value: object, error: type[Exception]
) -> None:
    with pytest.raises(error):
        OpenTelemetryMetricsConfiguration(MeterProvider().get_meter("t"), **{argument: value})  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="OpenTelemetryMetricsConfiguration"):
        OpenTelemetryMetricsEventSink(MeterProvider().get_meter("t"))  # pyrefly: ignore[bad-argument-type]


def _tracing(
    max_tracked: int = 10_000,
) -> tuple[OpenTelemetryTracingEventSink, InMemorySpanExporter]:
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    return (
        OpenTelemetryTracingEventSink(
            OpenTelemetryTracingConfiguration(
                provider.get_tracer("isolattice.tests"), max_tracked=max_tracked
            )
        ),
        exporter,
    )


def test_tracing_nests_execution_spans_under_the_sandbox_span() -> None:
    sink, exporter = _tracing()

    sink.emit(_event(EventKind.SANDBOX_CREATED, 0))
    sink.emit(_event(EventKind.EXECUTION_STARTED, 1, execution_id="a"))
    sink.emit(_event(EventKind.EXECUTION_PAUSED, 1.5, execution_id="a"))
    sink.emit(_event(EventKind.EXECUTION_FINISHED, 2, execution_id="a"))
    sink.emit(_event(EventKind.ARTIFACT_PUBLISHED, 3, artifact_key="secret-key"))
    sink.emit(_event(EventKind.SANDBOX_CLOSED, 4))

    execution, sandbox = exporter.get_finished_spans()
    assert (execution.name, sandbox.name) == ("isolattice.execution", "isolattice.sandbox")
    assert execution.parent is not None
    assert execution.parent.span_id == _ids(sandbox)[1]
    assert _ids(execution)[0] == _ids(sandbox)[0]
    assert _duration(execution) == 1_000_000_000
    assert _duration(sandbox) == 4_000_000_000
    assert _attributes(execution) == {
        "isolattice.backend": "podman",
        "isolattice.sandbox.id": "sandbox-1",
        "isolattice.execution.id": "a",
    }
    assert [event.name for event in execution.events] == ["execution.started", "execution.paused"]
    assert [event.name for event in sandbox.events] == ["artifact.published", "sandbox.closed"]
    for span in (execution, sandbox):
        assert span.status.status_code is StatusCode.UNSET
        for event in span.events:
            assert not event.attributes
        assert "secret-key" not in span.to_json()


def test_tracing_marks_failures_and_uncertain_termination_as_errors() -> None:
    sink, exporter = _tracing()

    sink.emit(_event(EventKind.SANDBOX_CREATED, 0))
    sink.emit(_event(EventKind.EXECUTION_STARTED, 1, execution_id="a"))
    sink.emit(_event(EventKind.EXECUTION_FAILED, 2, execution_id="a", error="SandboxTimeoutError"))
    sink.emit(_event(EventKind.TERMINATION_UNKNOWN, 3, phase="close"))
    sink.emit(_event(EventKind.SANDBOX_CLOSED, 4))

    execution, sandbox = exporter.get_finished_spans()
    assert execution.status.status_code is StatusCode.ERROR
    assert _attributes(execution)["error.type"] == "SandboxTimeoutError"
    assert sandbox.status.status_code is StatusCode.ERROR
    assert sandbox.status.description == "termination.unknown"


def test_tracing_ends_evicted_spans_with_an_error_and_ignores_unknown_ends() -> None:
    sink, exporter = _tracing(max_tracked=1)

    sink.emit(_event(EventKind.SANDBOX_CREATED, 0, sandbox_id="first"))
    sink.emit(_event(EventKind.SANDBOX_CREATED, 1, sandbox_id="second"))
    sink.emit(_event(EventKind.EXECUTION_FINISHED, 2, execution_id="unknown"))
    sink.emit(_event(EventKind.SANDBOX_CLOSED, 3, sandbox_id="first"))
    sink.emit(_event(EventKind.SANDBOX_CLOSED, 4, sandbox_id="second"))

    evicted, second = exporter.get_finished_spans()
    assert _attributes(evicted)["isolattice.sandbox.id"] == "first"
    assert evicted.status.description == "evicted before its terminal event"
    assert second.status.status_code is StatusCode.UNSET


def test_tracing_rejects_invalid_arguments() -> None:
    with pytest.raises(TypeError, match="tracer"):
        OpenTelemetryTracingEventSink(OpenTelemetryTracingConfiguration(object()))  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="max_tracked"):
        OpenTelemetryTracingEventSink(
            OpenTelemetryTracingConfiguration(TracerProvider().get_tracer("t"), max_tracked=0)
        )
