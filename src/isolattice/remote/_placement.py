"""Injectable placement strategies that order healthy remote endpoints."""

from __future__ import annotations

import abc
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from types import MappingProxyType
from typing import TYPE_CHECKING, ClassVar, override

from ..contracts import ExtensionPoint

if TYPE_CHECKING:
    from .client import RemoteEndpoint

__all__ = [
    "EndpointStatus",
    "LeastLoadedPlacement",
    "LowestLatencyPlacement",
    "PlacementRequest",
    "PlacementStrategy",
    "PriorityPlacement",
    "PriorityPlacementConfiguration",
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


@dataclass(frozen=True, slots=True)
class PlacementRequest:
    """The healthy endpoints :meth:`PlacementStrategy.order` ranks.

    Attributes:
        candidates: Endpoints with free capacity; normalized to a tuple.

    Raises:
        TypeError: If ``candidates`` is not a sequence of ``EndpointStatus`` values.
    """

    candidates: Sequence[EndpointStatus]

    def __post_init__(self) -> None:
        if isinstance(self.candidates, (str, bytes)) or not isinstance(self.candidates, Sequence):
            raise TypeError("candidates must be a sequence of EndpointStatus values")
        if not all(isinstance(status, EndpointStatus) for status in self.candidates):
            raise TypeError("candidates must contain only EndpointStatus values")
        object.__setattr__(self, "candidates", tuple(self.candidates))


class PlacementStrategy(ExtensionPoint):
    """Orders candidate endpoints; placement tries them in the returned order.

    ``RemoteBackend`` probes every endpoint's health, drops those that are
    unreachable, not accepting or at capacity, and passes the rest here. A
    session fails over to the next endpoint only when an endpoint definitively
    rejects it, so the order never weakens a policy: every endpoint must still
    admit and enforce it. Implementations must return a permutation of the
    candidates and must not perform I/O. Contract version 3 passes one
    :class:`PlacementRequest` to ``order``.
    """

    contract_version: ClassVar[int] = 3

    @abc.abstractmethod
    def order(self, request: PlacementRequest, /) -> Sequence[EndpointStatus]:
        """Return ``request.candidates`` in the order placement should try them."""


def _candidates(request: object) -> tuple[EndpointStatus, ...]:
    if not isinstance(request, PlacementRequest):
        raise TypeError("request must be a PlacementRequest")
    return tuple(request.candidates)


class LeastLoadedPlacement(PlacementStrategy):
    """Most free capacity first; ties keep the configured order. The default."""

    @override
    def order(self, request: PlacementRequest, /) -> Sequence[EndpointStatus]:
        return sorted(_candidates(request), key=lambda status: (-status.free, status.index))


@dataclass(frozen=True, slots=True)
class PriorityPlacementConfiguration:
    """Endpoint priorities for :class:`PriorityPlacement`.

    Attributes:
        priorities: Priority per endpoint URL; unlisted endpoints have priority 0.
            Trailing slashes are removed and the mapping is made read-only.

    Raises:
        TypeError: If it is not a mapping of string URLs to integers.
    """

    priorities: Mapping[str, int]

    def __post_init__(self) -> None:
        if not isinstance(self.priorities, Mapping):
            raise TypeError("priorities must map endpoint URLs to integers")
        values = dict(self.priorities)
        if not all(isinstance(url, str) for url in values) or not all(
            type(priority) is int for priority in values.values()
        ):
            raise TypeError("priorities must map endpoint URLs to integers")
        normalized = {url.rstrip("/"): priority for url, priority in values.items()}
        object.__setattr__(self, "priorities", MappingProxyType(normalized))


class PriorityPlacement(PlacementStrategy):
    """Highest configured priority first, then most free capacity.

    Args:
        configuration: Priority per endpoint URL.
    """

    def __init__(self, configuration: PriorityPlacementConfiguration, /) -> None:
        if not isinstance(configuration, PriorityPlacementConfiguration):
            raise TypeError("configuration must be a PriorityPlacementConfiguration")
        self._priorities = configuration.priorities

    @override
    def order(self, request: PlacementRequest, /) -> Sequence[EndpointStatus]:
        return sorted(
            _candidates(request),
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
    def order(self, request: PlacementRequest, /) -> Sequence[EndpointStatus]:
        ordered = sorted(_candidates(request), key=lambda status: status.index)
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
    def order(self, request: PlacementRequest, /) -> Sequence[EndpointStatus]:
        return sorted(
            _candidates(request), key=lambda status: (status.latency, -status.free, status.index)
        )
