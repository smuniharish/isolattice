"""Optional OpenTelemetry metrics integration for lifecycle events."""

from __future__ import annotations

from typing import override

from opentelemetry.metrics import Meter

from .events import EventSink, SandboxEvent

__all__ = ["OpenTelemetryMetricsEventSink"]


class OpenTelemetryMetricsEventSink(EventSink):
    """Count lifecycle events with an injected OpenTelemetry meter.

    Only the finite event kind is recorded as a metric attribute. Sandbox and
    execution identifiers, event details and workload data are not exported.
    Configure the meter provider and its readers/exporters in the application.

    Args:
        meter: Meter created by the application's OpenTelemetry provider.
        counter_name: Name of the lifecycle event counter.

    Raises:
        TypeError: If ``meter`` is not an OpenTelemetry ``Meter``.
        ValueError: If ``counter_name`` is empty.
    """

    def __init__(self, meter: Meter, *, counter_name: str = "isolattice.lifecycle.events") -> None:
        if not isinstance(meter, Meter):
            raise TypeError("meter must be an OpenTelemetry Meter")
        if not isinstance(counter_name, str):
            raise TypeError("counter_name must be a string")
        if not counter_name:
            raise ValueError("counter_name must not be empty")
        self._counter = meter.create_counter(
            counter_name,
            unit="{event}",
            description="Number of Isolattice lifecycle events",
        )

    @override
    def emit(self, event: SandboxEvent) -> None:
        """Record one event without exporting identifiers or event details."""
        self._counter.add(1, {"isolattice.event.kind": event.kind.value})
