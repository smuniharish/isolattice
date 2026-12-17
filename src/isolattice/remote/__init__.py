"""Remote execution: a server that proxies a backend and a client backend that uses it.

Install with the ``isolattice[remote]`` extra. The server authenticates every
request, journals ownership before allocating, expires sessions without heartbeats
and reconciles sessions a previous server process could not close.
"""

from ._placement import (
    EndpointStatus,
    LeastLoadedPlacement,
    LowestLatencyPlacement,
    PlacementStrategy,
    PriorityPlacement,
    RoundRobinPlacement,
)
from .client import RemoteBackend, RemoteBackendConfiguration, RemoteEndpoint
from .server import (
    Authenticator,
    RemoteAdmission,
    RemoteAdmissionRequest,
    RemoteServer,
    RemoteServerConfiguration,
    TokenAuthenticator,
    UnreconciledSession,
    UnreconciledSessionResolution,
    resolve_unreconciled_session,
    unreconciled_sessions,
)

__all__ = [
    "Authenticator",
    "EndpointStatus",
    "LeastLoadedPlacement",
    "LowestLatencyPlacement",
    "PlacementStrategy",
    "PriorityPlacement",
    "RemoteAdmission",
    "RemoteAdmissionRequest",
    "RemoteBackend",
    "RemoteBackendConfiguration",
    "RemoteEndpoint",
    "RemoteServer",
    "RemoteServerConfiguration",
    "RoundRobinPlacement",
    "TokenAuthenticator",
    "UnreconciledSession",
    "UnreconciledSessionResolution",
    "resolve_unreconciled_session",
    "unreconciled_sessions",
]
