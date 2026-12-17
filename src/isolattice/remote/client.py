"""Client backend that runs sandboxes on remote Isolattice servers."""

from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import json
import logging
import os
import ssl
import sys
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, NoReturn, override
from urllib.parse import urlsplit

import aiohttp

from .._async import raise_with_cleanup, settle
from ..backend import (
    Backend,
    BackendSession,
    Boundary,
    BoundaryCheckpointRequest,
    BoundaryCreationRequest,
    BoundaryRestoreRequest,
    BoundaryStartRequest,
    BoundaryTerminationRequest,
    ExitCodeRequest,
    PreparationRequest,
    ReconciliationRequest,
    RestoreEnvironmentRequest,
)
from ..backends._cli import reap_client
from ..errors import (
    SandboxArtifactError,
    SandboxBackendError,
    SandboxCapabilityError,
    SandboxExecutionError,
    SandboxStateError,
    SandboxTerminationError,
    TerminationVerificationError,
)
from ..models import (
    BackendReport,
    Capability,
    CapabilityEvidence,
    CapabilityState,
    ResourceUsage,
    SandboxPolicy,
    TerminationReport,
)
from . import _wire
from ._placement import EndpointStatus, LeastLoadedPlacement, PlacementRequest, PlacementStrategy

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence
    from pathlib import Path

__all__ = ["RemoteBackend", "RemoteBackendConfiguration", "RemoteEndpoint"]

_MAX_RESPONSE = 4 * 1024 * 1024
# A checkpoint transfer may take long overall, but never stalls longer than this.
_TRANSFER_IDLE = 300.0
_TRANSFER_CHUNK = 1024 * 1024
_NOT_PROXIED = (
    Capability.SNAPSHOTS,
    Capability.PAUSE,
    Capability.BIND_MOUNTS,
)
_STRENGTH = {
    CapabilityState.SUPPORTED: 2,
    CapabilityState.LIMITED: 1,
    CapabilityState.UNSUPPORTED: 0,
}
_logger = logging.getLogger("isolattice.remote")


def _loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


@dataclass(frozen=True, slots=True)
class RemoteEndpoint:
    """One remote server and the credentials used to reach it.

    Attributes:
        url: Server base URL. ``https`` is required unless the host is loopback.
        token: Bearer token; never included in ``repr`` or passed to helpers.
        ca_file: PEM bundle that verifies the server, instead of the system store.
        client_certificate: PEM client certificate for mutual TLS.
        client_key: PEM private key for ``client_certificate``, if stored separately.
    """

    url: str
    token: str = field(repr=False)
    ca_file: str | None = None
    client_certificate: str | None = None
    client_key: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.url, str) or not isinstance(self.token, str):
            raise TypeError("url and token must be strings")
        parsed = urlsplit(self.url)
        if parsed.scheme not in ("https", "http") or not parsed.hostname:
            raise ValueError("url must be an absolute https URL")
        if parsed.query or parsed.fragment or parsed.username or parsed.password:
            raise ValueError("url must not contain credentials, a query or a fragment")
        if parsed.scheme == "http" and not _loopback(parsed.hostname):
            raise ValueError("remote endpoints beyond loopback require https")
        if not self.token or any(character.isspace() for character in self.token):
            raise ValueError("token must be a non-empty string without whitespace")
        for name in ("ca_file", "client_certificate", "client_key"):
            value = getattr(self, name)
            if value is not None and (not isinstance(value, str) or not value):
                raise TypeError(f"{name} must be a non-empty path string")
        if self.client_key is not None and self.client_certificate is None:
            raise ValueError("client_key requires client_certificate")
        if parsed.scheme == "http" and (
            self.ca_file is not None or self.client_certificate is not None
        ):
            raise ValueError("TLS files require an https endpoint")

    @property
    def base(self) -> str:
        """The URL without a trailing slash."""
        return self.url.rstrip("/")


class _TransportError(SandboxBackendError):
    """The request may or may not have reached the server."""


class _CapacityError(SandboxBackendError):
    """The server definitively rejected the request for lack of capacity."""


def _ssl_context(endpoint: RemoteEndpoint) -> ssl.SSLContext | None:
    if not endpoint.base.startswith("https://"):
        return None
    context = ssl.create_default_context(cafile=endpoint.ca_file)
    if endpoint.client_certificate is not None:
        context.load_cert_chain(endpoint.client_certificate, endpoint.client_key)
    return context


def _remote_error(status: int, payload: object) -> Exception:
    detail = payload.get("error") if isinstance(payload, dict) else None
    if not isinstance(detail, dict):
        return SandboxBackendError(f"the remote server failed with HTTP status {status}")
    kind = detail.get("type")
    message = str(detail.get("message", ""))[: _wire.MAX_NOTE_LENGTH] or "remote failure"
    report: TerminationReport | None = None
    if "report" in detail:
        try:
            report = _wire.decode_report(detail["report"])
        except _wire.WireError:
            report = None
    match kind:
        case "capability":
            return SandboxCapabilityError(message)
        case "artifact":
            return SandboxArtifactError(message)
        case "state" | "conflict" | "not_found":
            return SandboxStateError(message)
        case "execution":
            return SandboxExecutionError(message)
        case "verification":
            return TerminationVerificationError(message, report)
        case "termination":
            return SandboxTerminationError(message, report)
        case "capacity":
            return _CapacityError(message)
        case _:
            return SandboxBackendError(message)


def _decode(status: int, data: bytes) -> _wire.JSON:
    if len(data) > _MAX_RESPONSE:
        raise SandboxBackendError("the remote response exceeded its 4 MiB limit")
    try:
        payload: object = json.loads(data)
    except ValueError:
        payload = None
    if status >= 400:
        raise _remote_error(status, payload)
    if not isinstance(payload, dict):
        raise SandboxBackendError("the remote server returned an invalid response")
    return payload


class _Api:
    def __init__(
        self, endpoint: RemoteEndpoint, http: aiohttp.ClientSession, context: ssl.SSLContext | None
    ) -> None:
        self.endpoint = endpoint
        self._http = http
        self._ssl: ssl.SSLContext | bool = context if context is not None else True

    async def close(self) -> None:
        await self._http.close()

    async def call(
        self,
        method: str,
        path: str,
        body: _wire.JSON | None = None,
        *,
        timeout: float,  # noqa: ASYNC109 - bounds one HTTP exchange
        headers: dict[str, str] | None = None,
    ) -> _wire.JSON:
        try:
            async with self._http.request(
                method,
                self.endpoint.base + path,
                json=body,
                headers={"Authorization": f"Bearer {self.endpoint.token}", **(headers or {})},
                ssl=self._ssl,
                timeout=aiohttp.ClientTimeout(total=max(timeout, 1.0)),
                allow_redirects=False,
            ) as response:
                data = await response.content.read(_MAX_RESPONSE + 1)
                status = response.status
        except (aiohttp.ClientError, TimeoutError, OSError) as error:
            raise _TransportError(
                f"remote endpoint {self.endpoint.base} could not be reached: {type(error).__name__}"
            ) from error
        return _decode(status, data)

    def _transfer_error(self, error: BaseException) -> _TransportError:
        return _TransportError(
            f"the checkpoint transfer with {self.endpoint.base} failed: {type(error).__name__}"
        )

    async def download(
        self,
        path: str,
        body: _wire.JSON,
        destination: Path,
        *,
        timeout: float,  # noqa: ASYNC109 - bounds connecting, not the transfer
    ) -> None:
        """Stream an archive to ``destination``, verifying its size and digest."""
        hasher = hashlib.sha256()
        size = 0
        try:
            async with self._http.request(
                "POST",
                self.endpoint.base + path,
                json=body,
                headers={"Authorization": f"Bearer {self.endpoint.token}"},
                ssl=self._ssl,
                timeout=aiohttp.ClientTimeout(
                    total=None, sock_connect=max(timeout, 1.0), sock_read=_TRANSFER_IDLE
                ),
                allow_redirects=False,
            ) as response:
                if response.status >= 400:
                    _decode(response.status, await response.content.read(_MAX_RESPONSE + 1))
                expected = response.headers.get(_wire.DIGEST_HEADER, "")
                length = response.content_length
                if (
                    _wire.SHA256.fullmatch(expected) is None
                    or length is None
                    or not 0 < length <= _wire.MAX_ARTIFACT_BYTES
                ):
                    raise SandboxBackendError(
                        "the remote checkpoint response has no valid digest or length"
                    )
                handle = await asyncio.to_thread(destination.open, "xb")
                try:
                    async for chunk in response.content.iter_chunked(_TRANSFER_CHUNK):
                        size += len(chunk)
                        if size > length:
                            raise SandboxArtifactError(
                                "the remote checkpoint exceeded its declared length"
                            )
                        hasher.update(chunk)
                        await asyncio.to_thread(handle.write, chunk)
                finally:
                    await asyncio.to_thread(handle.close)
        except (aiohttp.ClientError, TimeoutError) as error:
            raise self._transfer_error(error) from error
        if size != length or hasher.hexdigest() != expected:
            raise SandboxArtifactError("the remote checkpoint does not match its digest")

    async def upload(
        self,
        path: str,
        source: Path,
        *,
        timeout: float,  # noqa: ASYNC109 - bounds connecting, not the transfer
    ) -> _wire.JSON:
        """Stream ``source`` with its digest and return the JSON response."""
        size, digest = await asyncio.to_thread(_wire.file_digest, source)
        if not 0 < size <= _wire.MAX_ARTIFACT_BYTES:
            raise SandboxArtifactError("the checkpoint is empty or exceeds the transfer limit")
        handle = await asyncio.to_thread(source.open, "rb")
        try:
            async with self._http.request(
                "POST",
                self.endpoint.base + path,
                data=handle,
                headers={
                    "Authorization": f"Bearer {self.endpoint.token}",
                    "Content-Type": "application/octet-stream",
                    "Content-Length": str(size),
                    _wire.DIGEST_HEADER: digest,
                },
                ssl=self._ssl,
                timeout=aiohttp.ClientTimeout(
                    total=None, sock_connect=max(timeout, 1.0), sock_read=_TRANSFER_IDLE
                ),
                allow_redirects=False,
            ) as response:
                data = await response.content.read(_MAX_RESPONSE + 1)
                status = response.status
        except (aiohttp.ClientError, TimeoutError) as error:
            raise self._transfer_error(error) from error
        finally:
            await asyncio.to_thread(handle.close)
        return _decode(status, data)

    async def retry(
        self,
        method: str,
        path: str,
        body: _wire.JSON | None,
        deadline: float,
        *,
        headers: dict[str, str] | None = None,
    ) -> _wire.JSON:
        """Repeat an idempotent request after transport failures until ``deadline``."""
        loop = asyncio.get_running_loop()
        delay = 0.25
        while True:
            try:
                return await self.call(
                    method, path, body, timeout=deadline - loop.time(), headers=headers
                )
            except _TransportError:
                if loop.time() + delay >= deadline:
                    raise
            await asyncio.sleep(delay)
            delay = min(delay * 2, 5.0)


def _weakest(reports: Sequence[BackendReport]) -> dict[Capability, CapabilityEvidence]:
    combined: dict[Capability, CapabilityEvidence] = {}
    for capability in Capability:
        evidence = [report.capabilities.get(capability) for report in reports]
        if any(item is None for item in evidence):
            combined[capability] = CapabilityEvidence(
                CapabilityState.UNSUPPORTED, "not reported by every available endpoint"
            )
            continue
        present = [item for item in evidence if item is not None]
        combined[capability] = min(present, key=lambda item: _STRENGTH[item.state])
    for capability in _NOT_PROXIED:
        combined[capability] = CapabilityEvidence(
            CapabilityState.UNSUPPORTED, "not carried by the remote protocol"
        )
    return combined


def _reject_unproxied(policy: SandboxPolicy) -> None:
    unproxied = [item.value for item in policy.required_capabilities if item in _NOT_PROXIED]
    if unproxied:
        raise SandboxCapabilityError(
            f"remote sessions do not carry {', '.join(unproxied)}; "
            "run snapshots, pause and bind mounts on the server host"
        )


@dataclass(frozen=True, slots=True)
class RemoteBackendConfiguration:
    """Configuration of one :class:`RemoteBackend`.

    Attributes:
        endpoints: Distinct servers to place sessions on; normalized to a tuple.
        request_timeout: Bound on one control request, in seconds (1 to 600).
        attach_python: Interpreter that runs the attach helper; defaults to the
            current one. It must be able to import ``isolattice`` and ``aiohttp``.
        placement: Orders healthy endpoints; defaults to ``LeastLoadedPlacement``.

    Raises:
        TypeError: If an endpoint or the placement strategy has the wrong type.
        ValueError: If no endpoint is given or a limit is out of range.
    """

    endpoints: Sequence[RemoteEndpoint]
    request_timeout: float = 30.0
    attach_python: str | None = None
    placement: PlacementStrategy | None = None

    def __post_init__(self) -> None:
        if isinstance(self.endpoints, (str, bytes)) or not hasattr(self.endpoints, "__iter__"):
            raise TypeError("endpoints must be a sequence of RemoteEndpoint values")
        selected = tuple(self.endpoints)
        if not selected:
            raise ValueError("at least one remote endpoint is required")
        if not all(isinstance(endpoint, RemoteEndpoint) for endpoint in selected):
            raise TypeError("endpoints must be RemoteEndpoint values")
        if len({endpoint.base for endpoint in selected}) != len(selected):
            raise ValueError("remote endpoints must be distinct")
        if (
            isinstance(self.request_timeout, bool)
            or not isinstance(self.request_timeout, (int, float))
            or not 1.0 <= self.request_timeout <= 600.0
        ):
            raise ValueError("request_timeout must be between 1 and 600 seconds")
        if self.attach_python is not None and (
            not isinstance(self.attach_python, str) or not self.attach_python
        ):
            raise TypeError("attach_python must be a non-empty path string")
        if self.placement is not None and not isinstance(self.placement, PlacementStrategy):
            raise TypeError("placement must be a PlacementStrategy")
        object.__setattr__(self, "endpoints", selected)
        object.__setattr__(self, "request_timeout", float(self.request_timeout))


class RemoteBackend(Backend):
    """Runs sandboxes on one of several remote servers.

    Discovery reports the weakest state of each capability across the reachable
    endpoints, so a required guarantee holds wherever a session lands. A session is
    placed in the order chosen by ``placement`` (by default the healthy endpoint
    with the most free capacity first) and fails over only
    when an endpoint definitively rejects it; it never fails over when acceptance
    is unknown. Execution checkpoints and resource usage are proxied when the
    server's backend supports them: archives stream with a SHA-256 digest and are
    bounded at 16 GiB, so a checkpoint taken on one server with
    ``leave_running=False`` can be restored on another to move the workload.
    Snapshots, pause and bind mounts are not carried by the protocol.

    Args:
        configuration: The validated endpoints, timeouts and placement strategy.

    Raises:
        TypeError: If ``configuration`` is not a :class:`RemoteBackendConfiguration`.
    """

    def __init__(self, configuration: RemoteBackendConfiguration, /) -> None:
        if not isinstance(configuration, RemoteBackendConfiguration):
            raise TypeError("configuration must be a RemoteBackendConfiguration")
        self._strategy = (
            configuration.placement
            if configuration.placement is not None
            else LeastLoadedPlacement()
        )
        self._endpoints = configuration.endpoints
        self._timeout = configuration.request_timeout
        self._python = (
            configuration.attach_python
            if configuration.attach_python is not None
            else sys.executable
        )
        self._uncertain_preparations: dict[str, tuple[RemoteEndpoint, SandboxPolicy]] = {}

    async def _api(self, endpoint: RemoteEndpoint) -> _Api:
        context = await asyncio.to_thread(_ssl_context, endpoint)
        return _Api(endpoint, aiohttp.ClientSession(), context)

    async def _probe(self, endpoint: RemoteEndpoint, path: str) -> _wire.JSON:
        api = await self._api(endpoint)
        try:
            return await api.call("GET", path, timeout=self._timeout)
        finally:
            await api.close()

    @override
    async def discover(self) -> BackendReport:
        results = await asyncio.gather(
            *(self._probe(endpoint, "/v1/capabilities") for endpoint in self._endpoints),
            return_exceptions=True,
        )
        reports: list[BackendReport] = []
        problems: list[str] = []
        for endpoint, result in zip(self._endpoints, results, strict=True):
            if isinstance(result, BaseException):
                if not isinstance(result, Exception):
                    raise result
                problems.append(f"{endpoint.base}: {result}")
                continue
            try:
                report = _wire.decode_backend_report(result)
            except _wire.WireError as error:
                problems.append(f"{endpoint.base}: {error}")
                continue
            if report.available:
                reports.append(report)
            else:
                problems.append(f"{endpoint.base}: {report.error or 'backend unavailable'}")
        if not reports:
            return BackendReport(
                "remote",
                False,
                {},
                tuple(problems),
                "no remote endpoint is available",
            )
        names = sorted({report.name for report in reports})
        return BackendReport(
            "remote",
            True,
            _weakest(reports),
            (
                f"workloads run on remote {', '.join(names)} backends",
                *problems,
            ),
        )

    async def _placement(self) -> tuple[list[RemoteEndpoint], list[str]]:
        loop = asyncio.get_running_loop()

        async def timed(endpoint: RemoteEndpoint) -> tuple[_wire.JSON, float]:
            started = loop.time()
            health = await self._probe(endpoint, "/v1/health")
            return health, loop.time() - started

        results = await asyncio.gather(
            *(timed(endpoint) for endpoint in self._endpoints),
            return_exceptions=True,
        )
        candidates: list[EndpointStatus] = []
        problems: list[str] = []
        for index, (endpoint, outcome) in enumerate(zip(self._endpoints, results, strict=True)):
            if isinstance(outcome, BaseException):
                if not isinstance(outcome, Exception):
                    raise outcome
                problems.append(f"{endpoint.base}: {outcome}")
                continue
            result, latency = outcome
            sessions, maximum = result.get("sessions"), result.get("max_sessions")
            if (
                result.get("protocol") != _wire.PROTOCOL_VERSION
                or result.get("accepting") is not True
                or type(sessions) is not int
                or type(maximum) is not int
            ):
                problems.append(f"{endpoint.base}: not accepting protocol 1 sessions")
                continue
            if sessions >= maximum:
                problems.append(f"{endpoint.base}: at capacity")
                continue
            candidates.append(EndpointStatus(endpoint, index, sessions, maximum, latency))
        ordered = list(self._strategy.order(PlacementRequest(tuple(candidates))))
        if sorted(id(status) for status in ordered) != sorted(id(status) for status in candidates):
            raise SandboxBackendError(
                "the placement strategy did not return a permutation of the candidates"
            )
        return [status.endpoint for status in ordered], problems

    @override
    async def prepare(self, preparation: PreparationRequest, /) -> BackendSession:
        policy = preparation.policy
        sandbox_id = preparation.sandbox_id
        _reject_unproxied(policy)
        _wire.identifier(sandbox_id, "sandbox_id")
        if sandbox_id in self._uncertain_preparations:
            raise SandboxStateError("the previous remote admission must be reconciled first")
        candidates, problems = await self._placement()
        rejected_capability = False
        body: _wire.JSON = {"policy": _wire.encode_policy(policy)}
        loop = asyncio.get_running_loop()
        for endpoint in candidates:
            api = await self._api(endpoint)
            try:
                response = await api.retry(
                    "POST",
                    "/v1/sessions",
                    body,
                    loop.time() + policy.startup_timeout,
                    headers={"Idempotency-Key": sandbox_id},
                )
                session = _RemoteSession(api, response, policy, self._python, self._timeout)
            except (_CapacityError, SandboxCapabilityError) as error:
                await api.close()
                rejected_capability |= isinstance(error, SandboxCapabilityError)
                problems.append(f"{endpoint.base}: {error}")
                continue
            except BaseException as error:
                self._uncertain_preparations[sandbox_id] = (endpoint, policy)
                close = await settle(asyncio.create_task(api.close()))
                uncertain = TerminationVerificationError(
                    f"session acceptance on {endpoint.base} is unknown; "
                    "the operation must be reconciled"
                )
                uncertain.__cause__ = error
                if not isinstance(error, Exception):
                    raise_with_cleanup(
                        "remote admission and transport cleanup failed",
                        error,
                        uncertain,
                        close.error,
                        close.interrupted,
                    )
                raise_with_cleanup(
                    "remote admission and transport cleanup failed",
                    uncertain,
                    close.error,
                    close.interrupted,
                )
            return session
        summary = "; ".join(problems) or "no endpoint was configured"
        if rejected_capability:
            raise SandboxCapabilityError(f"no remote endpoint can enforce the policy: {summary}")
        raise SandboxBackendError(f"no remote endpoint accepted the session: {summary}")

    @override
    async def reconcile(
        self, reconciliation: ReconciliationRequest, /
    ) -> tuple[TerminationReport, ...]:
        sandbox_id = reconciliation.sandbox_id
        policy = reconciliation.policy
        pending = self._uncertain_preparations.get(sandbox_id)
        if pending is None:
            raise SandboxCapabilityError("no uncertain remote admission is recorded for this ID")
        endpoint, admission_policy = pending
        api = await self._api(endpoint)
        try:
            response = await api.retry(
                "POST",
                f"/v1/operations/{sandbox_id}/reconcile",
                {"policy": _wire.encode_policy(admission_policy)},
                asyncio.get_running_loop().time() + policy.cleanup_deadline,
            )
            if response.get("released") is not True:
                raise TerminationVerificationError("remote admission release was not verified")
        except (_TransportError, SandboxStateError) as error:
            raise TerminationVerificationError(
                "remote admission could not be reconciled"
            ) from error
        finally:
            await api.close()
        del self._uncertain_preparations[sandbox_id]
        return ()


class _RemoteSession(BackendSession):
    backend_name = "remote"

    def __init__(
        self,
        api: _Api,
        response: _wire.JSON,
        policy: SandboxPolicy,
        python: str,
        timeout: float,
    ) -> None:
        try:
            self._remote_id = _wire.identifier(response.get("session"), "session")
            lease = response.get("lease_seconds")
            if not isinstance(lease, (int, float)) or isinstance(lease, bool):
                raise _wire.WireError("lease_seconds must be a number")
            if not 3.0 <= lease <= 3600.0:
                raise _wire.WireError("lease_seconds is out of range")
            workspace = response.get("workspace_path")
            if workspace is not None:
                workspace = _wire.string(workspace, "workspace_path")
        except _wire.WireError as error:
            raise SandboxBackendError(f"the remote session response is invalid: {error}") from error
        self._api = api
        self._policy = policy
        self._python = python
        self._timeout = timeout
        self._workspace = workspace
        self._lease = float(lease)
        self._path = f"/v1/sessions/{self._remote_id}"
        self._released = False
        self._closed = False
        self._heartbeat = asyncio.create_task(
            self._renew(), name=f"isolattice-remote-lease-{self._remote_id}"
        )

    @property
    @override
    def workspace_path(self) -> str | None:
        return self._workspace

    def _deadline(self, seconds: float) -> float:
        return asyncio.get_running_loop().time() + seconds

    async def _renew(self) -> None:
        while True:
            await asyncio.sleep(self._lease / 3)
            try:
                await self._api.call("POST", self._path + "/heartbeat", timeout=self._lease / 3)
            except SandboxStateError:
                _logger.warning("remote session %s no longer accepts heartbeats", self._remote_id)
                return
            except Exception as error:
                _logger.warning(
                    "remote session %s heartbeat failed: %s", self._remote_id, type(error).__name__
                )

    def _execution_path(self, boundary: Boundary) -> str:
        return f"{self._path}/executions/{boundary.execution_id}"

    def _boundary(self, sandbox_id: str, execution_id: str) -> Boundary:
        _wire.identifier(execution_id, "execution_id")
        return Boundary(
            f"{self._remote_id}/{execution_id}",
            f"remote execution {execution_id} in session {self._remote_id} "
            f"on {self._api.endpoint.base}",
            sandbox_id,
            execution_id,
        )

    @override
    async def create_boundary(self, creation: BoundaryCreationRequest, /) -> Boundary:
        request = creation.execution
        sandbox_id = creation.sandbox_id
        execution_id = creation.execution_id
        register = creation.register
        boundary = self._boundary(sandbox_id, execution_id)
        # Registered before the request, so an unknown outcome is still terminated.
        register(boundary)
        await self._api.retry(
            "POST",
            self._path + "/executions",
            {"execution": execution_id, "request": _wire.encode_request(request)},
            self._deadline(self._policy.startup_timeout),
        )
        return boundary

    @override
    async def restore_boundary(self, restore: BoundaryRestoreRequest, /) -> Boundary:
        source = restore.source
        sandbox_id = restore.sandbox_id
        execution_id = restore.execution_id
        register = restore.register
        keep_connections = restore.keep_connections
        boundary = self._boundary(sandbox_id, execution_id)
        # Registered before the upload, so an unknown outcome is still terminated.
        register(boundary)
        query = "?keep_connections=true" if keep_connections else ""
        await self._api.upload(
            f"{self._path}/restores/{execution_id}{query}",
            source,
            timeout=self._policy.startup_timeout,
        )
        return boundary

    @override
    async def checkpoint(self, checkpoint: BoundaryCheckpointRequest, /) -> None:
        boundary = checkpoint.boundary
        destination = checkpoint.destination
        leave_running = checkpoint.leave_running
        await self._api.download(
            self._execution_path(boundary) + "/checkpoint",
            {"leave_running": leave_running},
            destination,
            timeout=self._timeout,
        )

    @override
    async def artifact_environment(self) -> Mapping[str, str]:
        response = await self._api.retry(
            "GET", self._path + "/environment", None, self._deadline(self._timeout)
        )
        try:
            return _wire.decode_environment(response.get("environment"))
        except _wire.WireError as error:
            raise SandboxBackendError(f"the remote environment is invalid: {error}") from error

    @override
    async def check_restore_environment(self, request: RestoreEnvironmentRequest, /) -> None:
        if not isinstance(request, RestoreEnvironmentRequest):
            raise TypeError("request must be a RestoreEnvironmentRequest")
        recorded = request.recorded
        await self._api.retry(
            "POST",
            self._path + "/environment/check",
            {"environment": dict(recorded)},
            self._deadline(self._timeout),
        )

    @override
    async def boundary_usage(self, boundary: Boundary) -> ResourceUsage:
        response = await self._api.retry(
            "GET", self._execution_path(boundary) + "/usage", None, self._deadline(self._timeout)
        )
        try:
            return _wire.decode_usage(response)
        except _wire.WireError as error:
            raise SandboxBackendError(f"the remote usage reading is invalid: {error}") from error

    @override
    async def start_boundary(self, start: BoundaryStartRequest, /) -> asyncio.subprocess.Process:
        boundary = start.boundary
        request = start.execution
        boundary.start_requested = True
        response = await self._api.retry(
            "POST",
            self._execution_path(boundary) + "/start",
            None,
            self._deadline(self._policy.startup_timeout),
        )
        ticket = response.get("ticket")
        if not isinstance(ticket, str) or not 16 <= len(ticket) <= 128:
            raise SandboxBackendError("the remote server returned an invalid attach ticket")
        endpoint = self._api.endpoint
        environment = {
            **os.environ,
            _wire.ATTACH_URL: "ws" + endpoint.base.removeprefix("http") + "/v1/attach",
            _wire.ATTACH_TICKET: ticket,
            _wire.ATTACH_STDIN: "1" if request.stdin is not None else "0",
        }
        environment.update(
            (name, value)
            for name, value in (
                (_wire.ATTACH_CA_FILE, endpoint.ca_file),
                (_wire.ATTACH_CERTIFICATE, endpoint.client_certificate),
                (_wire.ATTACH_KEY, endpoint.client_key),
            )
            if value is not None
        )
        spawn = asyncio.create_task(
            asyncio.create_subprocess_exec(
                self._python,
                "-W",
                "ignore",
                "-m",
                "isolattice.remote._attach",
                stdin=asyncio.subprocess.PIPE
                if request.stdin is not None
                else asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=environment,
            )
        )
        try:
            return await asyncio.shield(spawn)
        except asyncio.CancelledError:
            started = await settle(spawn)
            if started.value is not None:
                await reap_client(started.value, "remote attach")
            raise
        except OSError as error:
            raise SandboxExecutionError(
                f"the remote attach helper could not be started: {type(error).__name__}"
            ) from error

    @override
    async def workload_exited(self, boundary: Boundary) -> None:
        # The server ends the boundary's output before it reports the exit.
        return

    @override
    async def exit_code(self, query: ExitCodeRequest, /) -> int:
        boundary = query.boundary
        client_exit_code = query.client_exit_code
        if client_exit_code == _wire.ATTACH_LOST:
            raise SandboxBackendError(
                "the remote attach connection was lost before the workload exit was received"
            )
        if client_exit_code not in (_wire.ATTACH_EXITED, _wire.ATTACH_FAILED):
            raise SandboxBackendError(
                f"the remote attach helper failed with exit code {client_exit_code}"
            )
        response = await self._api.retry(
            "GET", self._execution_path(boundary) + "/exit", None, self._deadline(self._timeout)
        )
        code = response.get("exit_code")
        if type(code) is not int:
            raise SandboxBackendError("the remote server returned an invalid exit code")
        return code

    @override
    async def terminate(self, termination: BoundaryTerminationRequest, /) -> TerminationReport:
        boundary = termination.boundary
        policy = termination.policy
        force_requested = termination.force_requested
        path = self._execution_path(boundary)

        async def forward_force() -> None:
            await force_requested.wait()
            try:
                await self._api.call("POST", path + "/force", timeout=self._timeout)
            except Exception as error:
                _logger.warning("remote force request failed: %s", type(error).__name__)

        forcer = asyncio.create_task(forward_force())
        try:
            response = await self._api.retry(
                "POST",
                path + "/terminate",
                {"policy": _wire.encode_termination_policy(policy)},
                self._deadline(policy.cleanup_deadline),
            )
            return _wire.decode_report(response)
        except (_TransportError, SandboxStateError, _wire.WireError) as error:
            _unknown(boundary, error)
        finally:
            forcer.cancel()
            await asyncio.gather(forcer, return_exceptions=True)

    @override
    async def close(self) -> None:
        if self._closed:
            return
        self._heartbeat.cancel()
        await asyncio.gather(self._heartbeat, return_exceptions=True)
        if not self._released:
            await self._api.retry(
                "DELETE",
                self._path,
                None,
                self._deadline(self._policy.termination.cleanup_deadline),
            )
            self._released = True
        await self._api.close()
        self._closed = True


def _unknown(boundary: Boundary, error: Exception) -> NoReturn:
    report = TerminationReport(
        boundary.boundary_id,
        0,
        0,
        "unknown",
        False,
        (
            f"remote termination outcome is unknown: {error}"[: _wire.MAX_NOTE_LENGTH],
            "the server terminates the session when its lease expires",
        ),
    )
    raise TerminationVerificationError(
        "remote termination could not be verified; boundary state is unknown", report
    ) from error
