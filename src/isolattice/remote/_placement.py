"""Injectable placement strategies that order healthy remote endpoints."""

from __future__ import annotations

import abc
from dataclasses import dataclass
from typing import TYPE_CHECKING, override

from ..contracts import ExtensionPoint

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from .client import RemoteEndpoint

__all__ = [
    "EndpointStatus",
    "LeastLoadedPlacement",
    "LowestLatencyPlacement",
    "PlacementStrategy",
    "PriorityPlacement",
    "RoundRobinPlacement",
]


@dataclass(frozen=True, slots=True)
class EndpointStatus:
    """Health of one endpoint that is accepting sessions and has free capacity.

    Attributes:
        endpoint: The endpoint.
        index: Position of the endpoint in the configured sequence.
        sessions: Sessions the server reported as open.
        max_sessions: The server's session limit.
        latency: Measured round-trip time of the health probe, in seconds.
    """

    endpoint: RemoteEndpoint
    index: int
    sessions: int
    max_sessions: int
    latency: float

    @property
    def free(self) -> int:
        """Sessions the endpoint can still accept."""
        return self.max_sessions - self.sessions


class PlacementStrategy(ExtensionPoint):
    """Orders candidate endpoints; placement tries them in the returned order.

    ``RemoteBackend`` probes every endpoint's health, drops those that are
    unreachable, not accepting or at capacity, and passes the rest here. A
    session fails over to the next endpoint only when an endpoint definitively
    rejects it, so the order never weakens a policy: every endpoint must still
    admit and enforce it. Implementations must return a permutation of the
    candidates and must not perform I/O.
    """

    @abc.abstractmethod
    def order(self, candidates: Sequence[EndpointStatus]) -> Sequence[EndpointStatus]:
        """Return ``candidates`` in the order placement should try them."""


class LeastLoadedPlacement(PlacementStrategy):
    """Most free capacity first; ties keep the configured order. The default."""

    @override
    def order(self, candidates: Sequence[EndpointStatus]) -> Sequence[EndpointStatus]:
        return sorted(candidates, key=lambda status: (-status.free, status.index))


class PriorityPlacement(PlacementStrategy):
    """Highest configured priority first, then most free capacity.

    Args:
        priorities: Priority per endpoint URL; unlisted endpoints have priority 0.

    Raises:
        TypeError: If a key is not a string or a priority is not an integer.
    """

    def __init__(self, priorities: Mapping[str, int]) -> None:
        values = dict(priorities)
        if not all(isinstance(url, str) for url in values) or not all(
            type(priority) is int for priority in values.values()
        ):
            raise TypeError("priorities must map endpoint URLs to integers")
        self._priorities = {url.rstrip("/"): priority for url, priority in values.items()}

    @override
    def order(self, candidates: Sequence[EndpointStatus]) -> Sequence[EndpointStatus]:
        return sorted(
            candidates,
            key=lambda status: (
                -self._priorities.get(status.endpoint.base, 0),
                -status.free,
                status.index,
            ),
        )


class RoundRobinPlacement(PlacementStrategy):
    """Rotates the first choice through the configured endpoints in order.

    Each placement starts after the endpoint chosen first by the previous one,
    skipping endpoints that are currently unhealthy or full.
    """

    def __init__(self) -> None:
        self._last: int | None = None

    @override
    def order(self, candidates: Sequence[EndpointStatus]) -> Sequence[EndpointStatus]:
        ordered = sorted(candidates, key=lambda status: status.index)
        if not ordered:
            return ordered
        last = self._last
        start = next(
            (
                position
                for position, status in enumerate(ordered)
                if last is None or status.index > last
            ),
            0,
        )
        rotated = ordered[start:] + ordered[:start]
        self._last = rotated[0].index
        return rotated


class LowestLatencyPlacement(PlacementStrategy):
    """Fastest measured health probe first; ties prefer more free capacity."""

    @override
    def order(self, candidates: Sequence[EndpointStatus]) -> Sequence[EndpointStatus]:
        return sorted(candidates, key=lambda status: (status.latency, -status.free, status.index))
