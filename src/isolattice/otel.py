"""Optional OpenTelemetry metrics and tracing integrations for lifecycle events."""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
from typing import TYPE_CHECKING, override

from opentelemetry import trace
from opentelemetry.metrics import Meter
from opentelemetry.trace import Span, Status, StatusCode, Tracer

from .events import EventKind, EventSink, SandboxEvent

if TYPE_CHECKING:
    import datetime

__all__ = [
    "OpenTelemetryMetricsConfiguration",
    "OpenTelemetryMetricsEventSink",
    "OpenTelemetryTracingConfiguration",
    "OpenTelemetryTracingEventSink",
]

_EXECUTION_END = {
    EventKind.EXECUTION_FINISHED: "finished",
    EventKind.EXECUTION_FAILED: "failed",
}


def _name(value: object, name: str) -> str:
    if not isinstance(value, str):
        raise TypeError(f"{name} must be a string")
    if not value:
        raise ValueError(f"{name} must not be empty")
    return value


def _bound(value: object) -> int:
    if type(value) is not int or value < 1:
        raise ValueError("max_tracked must be a positive integer")
    return value


def _nanoseconds(timestamp: datetime.datetime) -> int:
    return int(timestamp.timestamp() * 1_000_000_000)


@dataclass(frozen=True, slots=True)
class OpenTelemetryMetricsConfiguration:
    """Configuration of one :class:`OpenTelemetryMetricsEventSink`.

    Attributes:
        meter: Meter created by the application's OpenTelemetry provider.
        counter_name: Name of the lifecycle event counter.
        duration_name: Name of the execution duration histogram, in seconds.
        lifetime_name: Name of the sandbox lifetime histogram, in seconds.
        max_tracked: Most open executions and sandboxes remembered at once.

    Raises:
        TypeError: If ``meter`` is not an OpenTelemetry ``Meter`` or a name is not
            a string.
        ValueError: If a name is empty or ``max_tracked`` is not positive.
    """

    meter: Meter
    counter_name: str = "isolattice.lifecycle.events"
    duration_name: str = "isolattice.execution.duration"
    lifetime_name: str = "isolattice.sandbox.lifetime"
    max_tracked: int = 10_000

    def __post_init__(self) -> None:
        if not isinstance(self.meter, Meter):
            raise TypeError("meter must be an OpenTelemetry Meter")
        _name(self.counter_name, "counter_name")
        _name(self.duration_name, "duration_name")
        _name(self.lifetime_name, "lifetime_name")
        _bound(self.max_tracked)


@dataclass(frozen=True, slots=True)
class OpenTelemetryTracingConfiguration:
    """Configuration of one :class:`OpenTelemetryTracingEventSink`.

    Attributes:
        tracer: Tracer created by the application's OpenTelemetry provider.
        max_tracked: Most sandbox and execution spans kept open at once.

    Raises:
        TypeError: If ``tracer`` is not an OpenTelemetry ``Tracer``.
        ValueError: If ``max_tracked`` is not positive.
    """

    tracer: Tracer
    max_tracked: int = 10_000

    def __post_init__(self) -> None:
        if not isinstance(self.tracer, Tracer):
            raise TypeError("tracer must be an OpenTelemetry Tracer")
        _bound(self.max_tracked)


class OpenTelemetryMetricsEventSink(EventSink):
    """Record lifecycle metrics with an injected OpenTelemetry meter.

    The sink counts every event by its finite kind, records each execution's
    duration from ``execution.started`` to ``execution.finished`` or
    ``execution.failed`` by outcome, and each sandbox's lifetime from
    ``sandbox.created`` to ``sandbox.closed``. Sandbox and execution identifiers,
    event details and workload data are never exported. Start times are kept for at
    most ``max_tracked`` open executions and sandboxes; the oldest is forgotten first,
    and its duration is then not recorded. Configure the meter provider and its
    readers/exporters in the application.

    Args:
        configuration: The meter, instrument names and tracking bound.

    Raises:
        TypeError: If ``configuration`` is not an
            :class:`OpenTelemetryMetricsConfiguration`.
    """

    def __init__(self, configuration: OpenTelemetryMetricsConfiguration, /) -> None:
        if not isinstance(configuration, OpenTelemetryMetricsConfiguration):
            raise TypeError("configuration must be an OpenTelemetryMetricsConfiguration")
        meter = configuration.meter
        self._max_tracked = configuration.max_tracked
        self._counter = meter.create_counter(
            configuration.counter_name,
            unit="{event}",
            description="Number of Isolattice lifecycle events",
        )
        self._duration = meter.create_histogram(
            configuration.duration_name, unit="s", description="Duration of Isolattice executions"
        )
        self._lifetime = meter.create_histogram(
            configuration.lifetime_name,
            unit="s",
            description="Lifetime of Isolattice sandbox instances",
        )
        self._executions: OrderedDict[str, datetime.datetime] = OrderedDict()
        self._sandboxes: OrderedDict[str, datetime.datetime] = OrderedDict()

    def _remember(
        self, starts: OrderedDict[str, datetime.datetime], key: str, at: datetime.datetime
    ) -> None:
        starts[key] = at
        starts.move_to_end(key)
        while len(starts) > self._max_tracked:
            starts.popitem(last=False)

    @override
    def emit(self, event: SandboxEvent) -> None:
        """Record one event without exporting identifiers or event details."""
        self._counter.add(1, {"isolattice.event.kind": event.kind.value})
        if event.kind is EventKind.SANDBOX_CREATED:
            self._remember(self._sandboxes, event.sandbox_id, event.timestamp)
        elif event.kind is EventKind.SANDBOX_CLOSED:
            started = self._sandboxes.pop(event.sandbox_id, None)
            if started is not None:
                self._lifetime.record(max(0.0, (event.timestamp - started).total_seconds()))
        elif event.execution_id is not None:
            key = f"{event.sandbox_id}/{event.execution_id}"
            if event.kind is EventKind.EXECUTION_STARTED:
                self._remember(self._executions, key, event.timestamp)
            elif (outcome := _EXECUTION_END.get(event.kind)) is not None:
                started = self._executions.pop(key, None)
                if started is not None:
                    self._duration.record(
                        max(0.0, (event.timestamp - started).total_seconds()),
                        {"isolattice.execution.outcome": outcome},
                    )


class OpenTelemetryTracingEventSink(EventSink):
    """Turn lifecycle events into OpenTelemetry spans with an injected tracer.

    Each sandbox instance becomes an ``isolattice.sandbox`` span from
    ``sandbox.created`` to ``sandbox.closed``, and each execution an
    ``isolattice.execution`` child span from ``execution.started`` to
    ``execution.finished`` or ``execution.failed``; span times are the event
    timestamps. Other events become span events named by their kind. Spans carry the
    backend name and the random sandbox and execution identifiers Isolattice
    generates; argv, environment, output and event details are never exported,
    except the exception class name of a failed execution. Failures, uncertain
    termination and cleanup failures set an error status. At most ``max_tracked``
    spans stay open; the oldest is then ended with an error status saying it was
    evicted before its terminal event. Configure the tracer provider and its
    exporters in the application.

    Args:
        configuration: The tracer and span tracking bound.

    Raises:
        TypeError: If ``configuration`` is not an
            :class:`OpenTelemetryTracingConfiguration`.
    """

    def __init__(self, configuration: OpenTelemetryTracingConfiguration, /) -> None:
        if not isinstance(configuration, OpenTelemetryTracingConfiguration):
            raise TypeError("configuration must be an OpenTelemetryTracingConfiguration")
        self._tracer = configuration.tracer
        self._max_tracked = configuration.max_tracked
        self._spans: OrderedDict[str, Span] = OrderedDict()

    def _open(self, key: str, span: Span) -> None:
        previous = self._spans.pop(key, None)
        if previous is not None:
            previous.set_status(Status(StatusCode.ERROR, "superseded by a repeated start event"))
            previous.end()
        self._spans[key] = span
        while len(self._spans) > self._max_tracked:
            _, evicted = self._spans.popitem(last=False)
            evicted.set_status(Status(StatusCode.ERROR, "evicted before its terminal event"))
            evicted.end()

    @override
    def emit(self, event: SandboxEvent) -> None:
        """Start, annotate or end the spans an event belongs to."""
        at = _nanoseconds(event.timestamp)
        sandbox_key = event.sandbox_id
        execution_key = (
            None if event.execution_id is None else f"{event.sandbox_id}/{event.execution_id}"
        )
        attributes = {
            "isolattice.backend": event.backend,
            "isolattice.sandbox.id": event.sandbox_id,
        }
        if event.kind is EventKind.SANDBOX_CREATED:
            span = self._tracer.start_span(
                "isolattice.sandbox", attributes=attributes, start_time=at
            )
            self._open(sandbox_key, span)
            return
        if event.kind is EventKind.EXECUTION_STARTED and execution_key is not None:
            parent = self._spans.get(sandbox_key)
            context = None if parent is None else trace.set_span_in_context(parent)
            span = self._tracer.start_span(
                "isolattice.execution",
                context=context,
                attributes={**attributes, "isolattice.execution.id": event.execution_id or ""},
                start_time=at,
            )
            span.add_event(event.kind.value, timestamp=at)
            self._open(execution_key, span)
            return
        if event.kind in _EXECUTION_END and execution_key is not None:
            span = self._spans.pop(execution_key, None)
            if span is None:
                return
            if event.kind is EventKind.EXECUTION_FAILED:
                error = event.detail.get("error")
                if isinstance(error, str):
                    span.set_attribute("error.type", error)
                span.set_status(Status(StatusCode.ERROR, "execution failed"))
            span.end(end_time=at)
            return
        if event.kind is EventKind.SANDBOX_CLOSED:
            span = self._spans.pop(sandbox_key, None)
            if span is not None:
                span.add_event(event.kind.value, timestamp=at)
                span.end(end_time=at)
            return
        target = None if execution_key is None else self._spans.get(execution_key)
        if target is None:
            target = self._spans.get(sandbox_key)
        if target is None:
            return
        target.add_event(event.kind.value, timestamp=at)
        if event.kind in (
            EventKind.TERMINATION_UNKNOWN,
            EventKind.SANDBOX_CLEANUP_FAILED,
            EventKind.LATE_CLEANUP_FAILED,
        ):
            target.set_status(Status(StatusCode.ERROR, event.kind.value))
