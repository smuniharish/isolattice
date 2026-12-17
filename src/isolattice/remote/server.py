"""Remote execution server that proxies a server-configured backend over HTTPS.

The server owns every backend session it creates. Ownership is journaled before any
allocation, sessions expire without client heartbeats, and sessions a previous
server process could not close are reconciled by identity on start and periodically.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import ipaddress
import json
import logging
import os
import secrets
import ssl
import struct
import time
import uuid
from abc import abstractmethod
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, ClassVar, Self, override

from aiohttp import WSMsgType, web

from .._artifacts import stage, unstage
from .._async import (
    contains_uncertain_termination,
    discard_remaining,
    raise_combined,
    raise_with_cleanup,
    reap_attach,
    root_exit,
    run_owned,
    settle,
    wait_until,
)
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
    RecoverablePreparationRequest,
    RecoverableReconciliationRequest,
    RecoveryContext,
    RecoveryResource,
    RestoreEnvironmentRequest,
    _preparation_session,
    _recovery_backend,
)
from ..contracts import ExtensionPoint
from ..errors import (
    SandboxArtifactError,
    SandboxBackendError,
    SandboxCapabilityError,
    SandboxError,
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
    ExecutionRequest,
    SandboxPolicy,
    TerminationPolicy,
    TerminationReport,
)
from ..termination import _require_terminated
from . import _wire
from ._journal import Journal
from ._wire import (
    CHANNEL_EXIT,
    CHANNEL_FAILED,
    CHANNEL_STDERR,
    CHANNEL_STDIN,
    CHANNEL_STDIN_EOF,
    CHANNEL_STDOUT,
    CHUNK_SIZE,
    DIGEST_HEADER,
    MAX_ARTIFACT_BYTES,
    MAX_FRAME,
    SHA256,
    TICKET_HEADER,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable
    from types import TracebackType

    from aiohttp.typedefs import Handler, Middleware

    from ._journal import SessionRecord

__all__ = [
    "AuthenticationRequest",
    "Authenticator",
    "RemoteAdmission",
    "RemoteAdmissionRequest",
    "RemoteServer",
    "RemoteServerConfiguration",
    "TokenAuthenticator",
    "TokenAuthenticatorConfiguration",
    "UnreconciledSession",
    "UnreconciledSessionResolution",
    "UnreconciledSessionsRequest",
    "resolve_unreconciled_session",
    "unreconciled_sessions",
]

_TICKET_SECONDS = 60.0
_MAINTENANCE_INTERVAL = 1.0
_RECONCILE_INTERVAL = 30.0
_JOURNAL_RETENTION = 7 * 24 * 3600.0
_DRAIN_TIMEOUT = 5.0
_MAX_BODY = 4 * 1024 * 1024
_TRANSFER_CHUNK = 1024 * 1024
_NOT_PROXIED = (
    Capability.SNAPSHOTS,
    Capability.PAUSE,
    Capability.BIND_MOUNTS,
)
_logger = logging.getLogger("isolattice.remote")
_OWNER = web.RequestKey("owner", str)


@dataclass(frozen=True, slots=True)
class AuthenticationRequest:
    """A presented bearer token for :meth:`Authenticator.authenticate`.

    Attributes:
        token: The bearer credential; excluded from ``repr``.

    Raises:
        TypeError: If ``token`` is not a string.
        ValueError: If ``token`` is empty.
    """

    token: str = field(repr=False)

    def __post_init__(self) -> None:
        if not isinstance(self.token, str):
            raise TypeError("token must be a string")
        if not self.token:
            raise ValueError("token must not be empty")


class Authenticator(ExtensionPoint):
    """Maps a presented bearer token to the owner it authenticates.

    Contract version 3 passes one :class:`AuthenticationRequest` to ``authenticate``.
    """

    contract_version: ClassVar[int] = 3

    @abstractmethod
    async def authenticate(self, request: AuthenticationRequest, /) -> str | None:
        """Return the owner of ``request.token``, or ``None`` if it is not valid.

        Owners partition every session; one owner can never see another's. The
        server rejects the request if the owner is not a string of 1 to 128
        characters, and fails closed if this method raises.
        """


@dataclass(frozen=True, slots=True)
class TokenAuthenticatorConfiguration:
    """The static bearer tokens accepted by :class:`TokenAuthenticator`.

    Attributes:
        tokens: Mapping of bearer token to owner name; excluded from ``repr``.
            Tokens must have at least 32 characters; owners must be 1 to 128
            characters. Copied into a read-only mapping.

    Raises:
        TypeError: If ``tokens`` is not a string mapping.
        ValueError: If it is empty or a token or owner is malformed.
    """

    tokens: Mapping[str, str] = field(repr=False)

    def __post_init__(self) -> None:
        if not isinstance(self.tokens, Mapping):
            raise TypeError("tokens must be a mapping of token to owner")
        copied = dict(self.tokens)
        for token, owner in copied.items():
            if not isinstance(token, str) or not isinstance(owner, str):
                raise TypeError("tokens must map string tokens to string owners")
            if len(token) < 32:
                raise ValueError("remote tokens must have at least 32 characters")
            if not 1 <= len(owner) <= 128:
                raise ValueError("token owners must have 1 to 128 characters")
        if not copied:
            raise ValueError("at least one remote token is required")
        object.__setattr__(self, "tokens", MappingProxyType(copied))


class TokenAuthenticator(Authenticator):
    """Authenticates static bearer tokens in constant time.

    Only SHA-256 digests of the tokens are retained.

    Args:
        configuration: The accepted tokens and their owners.
    """

    def __init__(self, configuration: TokenAuthenticatorConfiguration, /) -> None:
        if not isinstance(configuration, TokenAuthenticatorConfiguration):
            raise TypeError("configuration must be a TokenAuthenticatorConfiguration")
        self._digests = tuple(
            (hashlib.sha256(token.encode()).digest(), owner)
            for token, owner in configuration.tokens.items()
        )

    @override
    async def authenticate(self, request: AuthenticationRequest, /) -> str | None:
        if not isinstance(request, AuthenticationRequest):
            raise TypeError("request must be an AuthenticationRequest")
        presented = hashlib.sha256(request.token.encode()).digest()
        owner: str | None = None
        for digest, candidate in self._digests:
            if hmac.compare_digest(digest, presented):
                owner = candidate
        return owner


@dataclass(frozen=True, slots=True)
class RemoteAdmissionRequest:
    """One session admission decision for :class:`RemoteAdmission`.

    Attributes:
        owner: The authenticated owner requesting the session.
        policy: The policy the session would run under.

    Raises:
        TypeError: If ``owner`` is not a string or ``policy`` is not a policy.
        ValueError: If ``owner`` is not 1 to 128 characters.
    """

    owner: str
    policy: SandboxPolicy

    def __post_init__(self) -> None:
        if not isinstance(self.owner, str):
            raise TypeError("owner must be a string")
        if not 1 <= len(self.owner) <= 128:
            raise ValueError("owner must have 1 to 128 characters")
        if not isinstance(self.policy, SandboxPolicy):
            raise TypeError("policy must be a SandboxPolicy")


class RemoteAdmission(ExtensionPoint):
    """Server-side policy admission, applied before any backend allocation."""

    contract_version: ClassVar[int] = 3

    @abstractmethod
    async def admit(self, request: RemoteAdmissionRequest, /) -> None:
        """Accept ``request.policy`` for ``request.owner`` or raise ``SandboxCapabilityError``."""


class _ApiError(Exception):
    def __init__(self, kind: str, status: int, message: str) -> None:
        super().__init__(message)
        self.kind = kind
        self.status = status


@dataclass(eq=False, slots=True)
class _Execution:
    execution_id: str
    digest: str
    request: ExecutionRequest
    frames: asyncio.Queue[tuple[int, bytes]]
    boundary: Boundary | None = None
    upload: asyncio.Task[None] | None = None
    checkpoint_transfers: set[asyncio.Task[web.StreamResponse]] = field(default_factory=set)
    checkpoint_staging: set[Path] = field(default_factory=set)
    created: asyncio.Task[Boundary] | None = None
    started: asyncio.Task[None] | None = None
    process: asyncio.subprocess.Process | None = None
    driver: asyncio.Task[None] | None = None
    exit_code: int | None = None
    failure: BaseException | None = None
    stdin_failed: bool = False
    ticket: str | None = None
    attached: web.WebSocketResponse | None = None
    force: asyncio.Event = field(default_factory=asyncio.Event)
    termination: asyncio.Task[TerminationReport] | None = None
    verified_termination: TerminationReport | None = None
    # The uploaded checkpoint of a restored execution, kept until it is terminated.
    staging: Path | None = None


@dataclass(eq=False, slots=True)
class _Session:
    sandbox_id: str
    owner: str
    policy: SandboxPolicy
    backend: BackendSession
    lease_deadline: float
    executions: dict[str, _Execution] = field(default_factory=dict)
    tombstones: set[str] = field(default_factory=set)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    closing: asyncio.Task[None] | None = None
    closing_started: float | None = None
    backend_closed: bool = False


@dataclass(frozen=True, slots=True)
class _Ticket:
    owner: str
    sandbox_id: str
    execution_id: str
    deadline: float


def _is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _exception_leaves(error: BaseException) -> list[BaseException]:
    leaves: list[BaseException] = []
    pending: list[BaseException] = [error]
    while pending:
        current = pending.pop()
        if isinstance(current, BaseExceptionGroup):
            pending.extend(reversed(current.exceptions))
        else:
            leaves.append(current)
    return leaves


def _classify(error: BaseException) -> tuple[str, int, str, TerminationReport | None]:
    if isinstance(error, BaseExceptionGroup):
        for leaf in _exception_leaves(error):
            if isinstance(leaf, TerminationVerificationError):
                return _classify(leaf)
        return "verification", 500, "remote operation and cleanup could not be verified", None
    match error:
        case _ApiError():
            return error.kind, error.status, str(error), None
        case _wire.WireError():
            return "invalid", 400, str(error), None
        case TerminationVerificationError():
            return (
                "verification",
                500,
                "remote termination or release could not be verified",
                error.report,
            )
        case SandboxTerminationError():
            return "termination", 500, "the remote termination operation failed", error.report
        case SandboxCapabilityError():
            return "capability", 422, "the remote capability requirements were not satisfied", None
        case SandboxArtifactError():
            return "artifact", 422, "the remote artifact operation failed", None
        case SandboxStateError():
            return "state", 409, "the remote resource is not in the required state", None
        case SandboxExecutionError():
            return "execution", 422, "the remote execution failed", None
        case SandboxError():
            return "backend", 502, "the remote backend operation failed", None
        case _:
            return "backend", 500, "the remote server failed; see its logs", None


def _remote_report(report: TerminationReport, boundary_id: str) -> TerminationReport:
    return replace(
        report,
        boundary_id=boundary_id,
        notes=("backend diagnostic details withheld",) if report.notes else (),
    )


def _failure_body(
    error: BaseException, *, boundary_id: str | None = None
) -> tuple[int, _wire.JSON]:
    kind, status, message, report = _classify(error)
    if status == 500 and kind == "backend":
        _logger.error("remote request failed: %s", type(error).__name__)
    detail: _wire.JSON = {"type": kind, "message": message[: _wire.MAX_NOTE_LENGTH]}
    if report is not None and boundary_id is not None:
        detail["report"] = _wire.encode_report(_remote_report(report, boundary_id))
    return status, {"error": detail}


async def _body(request: web.Request) -> object:
    try:
        return json.loads(await request.read())
    except ValueError as error:
        raise _wire.WireError("the request body must be JSON") from error


@dataclass(frozen=True, slots=True)
class RemoteServerConfiguration:
    """Configuration of one :class:`RemoteServer`.

    Without ``ssl_context`` the server only binds a loopback address.

    Attributes:
        backend: The server-side backend every remote session runs on.
        authenticator: Maps bearer tokens to owners.
        journal: SQLite file recording operations and owned sessions. Keep it on
            durable storage; a restarted server reconciles the sessions it lists.
        host: Address to bind.
        port: TCP port; ``0`` picks a free port, see :attr:`RemoteServer.url`.
        ssl_context: Server TLS context; require client certificates in it for mTLS.
        admission: Optional server-side policy admission.
        max_sessions: Maximum sessions owned, including unresolved cleanup.
        lease_seconds: Sessions without a heartbeat for this long begin cleanup.
        termination: Termination policy for lease expiry, shutdown and reconciliation.

    Raises:
        TypeError: If a field has the wrong type.
        ValueError: If a limit is out of range or a non-loopback bind has no TLS.
    """

    backend: Backend
    authenticator: Authenticator
    journal: str | os.PathLike[str]
    host: str = "127.0.0.1"
    port: int = 0
    ssl_context: ssl.SSLContext | None = field(default=None, repr=False)
    admission: RemoteAdmission | None = None
    max_sessions: int = 16
    lease_seconds: float = 30.0
    termination: TerminationPolicy = field(default_factory=TerminationPolicy)

    def __post_init__(self) -> None:
        if not isinstance(self.backend, Backend):
            raise TypeError("backend must be a Backend")
        if not isinstance(self.authenticator, Authenticator):
            raise TypeError("authenticator must be an Authenticator")
        if not isinstance(self.journal, (str, os.PathLike)) or not os.fspath(self.journal):
            raise TypeError("journal must be a non-empty path")
        if self.admission is not None and not isinstance(self.admission, RemoteAdmission):
            raise TypeError("admission must be a RemoteAdmission")
        if self.ssl_context is not None and not isinstance(self.ssl_context, ssl.SSLContext):
            raise TypeError("ssl_context must be an ssl.SSLContext")
        if not isinstance(self.host, str) or not self.host:
            raise TypeError("host must be a non-empty string")
        if self.ssl_context is None and not _is_loopback(self.host):
            raise ValueError("a remote server bound beyond loopback requires ssl_context")
        if type(self.port) is not int or not 0 <= self.port <= 65535:
            raise ValueError("port must be an integer from 0 to 65535")
        if type(self.max_sessions) is not int or self.max_sessions < 1:
            raise ValueError("max_sessions must be a positive integer")
        if (
            isinstance(self.lease_seconds, bool)
            or not isinstance(self.lease_seconds, (int, float))
            or not 3.0 <= self.lease_seconds <= 3600.0
        ):
            raise ValueError("lease_seconds must be between 3 and 3600 seconds")
        if not isinstance(self.termination, TerminationPolicy):
            raise TypeError("termination must be a TerminationPolicy")
        object.__setattr__(self, "lease_seconds", float(self.lease_seconds))


class RemoteServer:
    """Serves one backend to authenticated remote clients.

    Use it as an async context manager; leaving it terminates and closes every
    session.

    Args:
        configuration: The validated server configuration.

    Raises:
        TypeError: If ``configuration`` is not a :class:`RemoteServerConfiguration`.
    """

    def __init__(self, configuration: RemoteServerConfiguration, /) -> None:
        if not isinstance(configuration, RemoteServerConfiguration):
            raise TypeError("configuration must be a RemoteServerConfiguration")
        self._backend = configuration.backend
        self._authenticator = configuration.authenticator
        self._admission = configuration.admission
        self._journal = Journal(Path(configuration.journal))
        self._host = configuration.host
        self._port = configuration.port
        self._ssl = configuration.ssl_context
        self._max_sessions = configuration.max_sessions
        self._lease = configuration.lease_seconds
        self._termination = configuration.termination
        self._sessions: dict[str, _Session] = {}
        self._pending: dict[tuple[str, str], asyncio.Task[_wire.JSON]] = {}
        self._preparing: set[str] = set()
        self._tickets: dict[str, _Ticket] = {}
        self._unreconciled: dict[str, str] = {}
        self._admission_lock = asyncio.Lock()
        self._runner: web.AppRunner | None = None
        self._startup_task: asyncio.Task[None] | None = None
        self._journal_owned = False
        self._closing = False
        self._maintenance: asyncio.Task[None] | None = None
        self._shutdown_task: asyncio.Task[None] | None = None
        self._admission_barrier: asyncio.Task[tuple[asyncio.Task[_wire.JSON], ...]] | None = None
        self._reconciliation_task: asyncio.Task[None] | None = None
        self._reconciliations: dict[str, asyncio.Task[None]] = {}
        self._runner_cleanup: asyncio.Task[None] | None = None
        self._journal_cleanup: asyncio.Task[None] | None = None
        self._accepting = False
        self._url: str | None = None

    @property
    def url(self) -> str:
        """Base URL clients connect to; available once the server has started."""
        if self._url is None:
            raise SandboxStateError("the remote server is not running")
        return self._url

    @property
    def unreconciled(self) -> Mapping[str, str]:
        """Sessions whose resources could not be verified released, with the reason."""
        return dict(self._unreconciled)

    @property
    def open_sessions(self) -> int:
        """Owned sessions, including preparation and unresolved release."""
        return len(self._sessions.keys() | self._preparing | self._unreconciled.keys())

    async def __aenter__(self) -> Self:
        await self.start()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        try:
            await self.close()
        except BaseException as cleanup:
            raise_combined("remote server body and shutdown failed", exc, cleanup)

    async def start(self) -> None:
        """Open the journal, reconcile interrupted sessions and start serving."""
        if self._startup_task is not None or self._runner is not None or self._journal_owned:
            raise SandboxStateError("the remote server is running or requires cleanup")
        self._shutdown_task = None
        self._admission_barrier = None
        self._reconciliation_task = None
        self._runner_cleanup = None
        self._journal_cleanup = None
        self._closing = False
        self._journal_owned = True
        task = asyncio.create_task(self._start_serving(), name="isolattice-remote-startup")
        task.add_done_callback(self._observe_task)
        self._startup_task = task
        try:
            await asyncio.shield(task)
        except BaseException as failure:
            if isinstance(failure, asyncio.CancelledError) and not task.done():
                task.cancel()
            cleanup = await settle(asyncio.create_task(self.close()))
            raise_with_cleanup(
                "remote server startup and cleanup failed",
                failure,
                cleanup.error,
                cleanup.interrupted,
            )

    async def _start_serving(self) -> None:
        await self._journal.open()
        await self._journal.fail_interrupted_operations(
            {
                "error": {"type": "backend", "message": "the remote server restarted"},
                "status": 503,
            }
        )
        records = await self._journal.unfinished_sessions()
        if records:
            for record in records:
                self._unreconciled[record.sandbox_id] = "session reconciliation pending"
            reconciliation = self._start_reconciliation()
            deadline = asyncio.get_running_loop().time() + self._termination.cleanup_deadline
            interrupted = await wait_until(reconciliation, deadline)
            if interrupted is not None:
                raise interrupted
            if reconciliation.done():
                reconciliation.result()
        if self._closing:
            raise SandboxStateError("the remote server is closing")
        application = web.Application(client_max_size=_MAX_BODY, middlewares=[self._middleware()])
        self._routes(application)
        runner = web.AppRunner(application, handle_signals=False, access_log=None)
        self._runner = runner
        await runner.setup()
        if self._closing:
            raise SandboxStateError("the remote server is closing")
        site = web.TCPSite(runner, self._host, self._port, ssl_context=self._ssl)
        await site.start()
        if self._closing:
            raise SandboxStateError("the remote server is closing")
        address = runner.addresses[0]
        host = address[0]
        if ":" in host:
            host = f"[{host}]"
        self._url = f"{'https' if self._ssl is not None else 'http'}://{host}:{address[1]}"
        self._accepting = True
        self._maintenance = asyncio.create_task(self._maintain(), name="isolattice-remote-leases")
        self._maintenance.add_done_callback(self._maintenance_finished)

    async def close(self) -> None:
        """Stop serving and verify release, retaining failed cleanup for a retry."""
        if self._startup_task is None and self._runner is None and not self._journal_owned:
            return
        self._closing = True
        self._accepting = False
        if self._shutdown_task is None or self._shutdown_task.done():
            self._shutdown_task = asyncio.create_task(self._shutdown())
        outcome = await settle(self._shutdown_task)
        raise_combined(
            "remote server close cancelled or failed", outcome.interrupted, outcome.error
        )

    @staticmethod
    def _observe_task(task: asyncio.Task[object]) -> None:
        if not task.cancelled() and (error := task.exception()) is not None:
            _logger.warning(
                "remote owned task %s failed: %s", task.get_name(), type(error).__name__
            )

    def _maintenance_finished(self, task: asyncio.Task[None]) -> None:
        if not task.cancelled() and task.exception() is not None:
            self._accepting = False
            self._observe_task(task)

    async def _shutdown(self) -> None:
        deadline = asyncio.get_running_loop().time() + self._termination.cleanup_deadline
        failures: list[BaseException] = []

        async def wait(task: asyncio.Task[object], message: str) -> bool:
            await wait_until(task, deadline)
            if not task.done():
                failures.append(TerminationVerificationError(message))
                return False
            try:
                task.result()
            except BaseException as error:
                failures.append(error)
                return False
            return True

        if self._startup_task is not None:
            await wait_until(self._startup_task, deadline)
            if not self._startup_task.done():
                raise TerminationVerificationError("remote server startup is still shutting down")
        runner = self._runner
        if self._maintenance is not None:
            if not self._maintenance.done():
                self._maintenance.cancel()
                await wait_until(self._maintenance, deadline)
            if not self._maintenance.done():
                failures.append(
                    TerminationVerificationError("remote maintenance is still shutting down")
                )
            elif not self._maintenance.cancelled():
                error = self._maintenance.exception()
                if error is not None:
                    failures.append(error)
                    self._maintenance = None
        if self._admission_barrier is None:

            async def accepted() -> tuple[asyncio.Task[_wire.JSON], ...]:
                async with self._admission_lock:
                    return tuple(self._pending.values())

            self._admission_barrier = asyncio.create_task(accepted())
            self._admission_barrier.add_done_callback(self._observe_task)
        barrier = self._admission_barrier
        if await wait(barrier, "remote admissions are still being tracked"):
            for pending in barrier.result():
                await wait_until(pending, deadline)
                if not pending.done():
                    failures.append(
                        TerminationVerificationError("remote session preparation is still running")
                    )
        session_closures = [
            (session, self._start_session_close(session))
            for session in tuple(self._sessions.values())
        ]
        for session, cleanup in session_closures:
            await wait(
                cleanup,
                f"remote session {session.sandbox_id} cleanup is still running",
            )
        if failures:
            raise_combined("remote server shutdown failed", *failures)
        task = self._reconciliation_task
        if (
            task is not None
            and not task.done()
            and not await wait(task, "remote session reconciliation is still running")
        ):
            raise_combined("remote server shutdown failed", *failures)
        if (
            self._unreconciled
            or self._reconciliations
            or (
                task is not None
                and task.done()
                and (task.cancelled() or task.exception() is not None)
            )
        ):
            task = self._start_reconciliation()
            if not await wait(task, "remote session reconciliation is still running"):
                raise_combined("remote server shutdown failed", *failures)
            if self._unreconciled or self._reconciliations:
                raise TerminationVerificationError(
                    "remote sessions remain unreconciled; their resources are still owned"
                )
        if runner is not None:
            if self._runner_cleanup is None or (
                self._runner_cleanup.done()
                and (
                    self._runner_cleanup.cancelled() or self._runner_cleanup.exception() is not None
                )
            ):
                self._runner_cleanup = asyncio.create_task(runner.cleanup())
                self._runner_cleanup.add_done_callback(self._observe_task)
            if not await wait(self._runner_cleanup, "remote listener cleanup is still running"):
                raise_combined("remote server shutdown failed", *failures)
        if self._journal_owned:
            if self._journal_cleanup is None or (
                self._journal_cleanup.done()
                and (
                    self._journal_cleanup.cancelled()
                    or self._journal_cleanup.exception() is not None
                )
            ):
                self._journal_cleanup = asyncio.create_task(self._journal.close())
                self._journal_cleanup.add_done_callback(self._observe_task)
            if not await wait(self._journal_cleanup, "remote journal cleanup is still running"):
                raise_combined("remote server shutdown failed", *failures)
        self._runner = None
        self._startup_task = None
        self._journal_owned = False
        self._maintenance = None
        self._url = None

    def _routes(self, application: web.Application) -> None:
        session = "/v1/sessions/{sandbox_id}"
        execution = session + "/executions/{execution_id}"
        application.add_routes(
            [
                web.get("/v1/health", self._health),
                web.get("/v1/capabilities", self._capabilities),
                web.post("/v1/sessions", self._create_session),
                web.post("/v1/operations/{key}/reconcile", self._reconcile_admission),
                web.post(session + "/heartbeat", self._heartbeat),
                web.get(session + "/environment", self._environment),
                web.post(session + "/environment/check", self._check_environment),
                web.post(session + "/restores/{execution_id}", self._restore_execution),
                web.delete(session, self._delete_session),
                web.post(session + "/executions", self._create_execution),
                web.post(execution + "/start", self._start_execution),
                web.get(execution + "/exit", self._exit_code),
                web.post(execution + "/terminate", self._terminate_execution),
                web.post(execution + "/force", self._force_execution),
                web.post(execution + "/checkpoint", self._checkpoint_execution),
                web.get(execution + "/usage", self._usage),
                web.get("/v1/attach", self._attach),
            ]
        )

    def _middleware(self) -> Middleware:
        @web.middleware
        async def guard(request: web.Request, handler: Handler) -> web.StreamResponse:
            try:
                if request.path != "/v1/attach":
                    request[_OWNER] = await self._owner(request)
                return await handler(request)
            except web.HTTPException:
                raise
            except (Exception, BaseExceptionGroup) as error:
                if isinstance(error, BaseExceptionGroup):
                    current = asyncio.current_task()
                    if (current is not None and current.cancelling()) or any(
                        not isinstance(leaf, (Exception, asyncio.CancelledError))
                        for leaf in _exception_leaves(error)
                    ):
                        raise
                session_id = request.match_info.get("sandbox_id", "")
                execution_id = request.match_info.get("execution_id", "")
                boundary_id = (
                    f"{session_id}/{execution_id}"
                    if _wire.ID.fullmatch(session_id) and _wire.ID.fullmatch(execution_id)
                    else None
                )
                status, body = _failure_body(error, boundary_id=boundary_id)
                return web.json_response(body, status=status)

        return guard

    async def _owner(self, request: web.Request) -> str:
        header = request.headers.get("Authorization", "")
        scheme, _, token = header.partition(" ")
        if scheme != "Bearer" or not token or len(token) > 4096:
            raise _ApiError("unauthorized", 401, "a bearer token is required")
        owner = await self._authenticator.authenticate(AuthenticationRequest(token))
        if owner is None:
            raise _ApiError("unauthorized", 401, "the bearer token is not valid")
        # Owners partition sessions, so a malformed owner from a custom
        # authenticator is refused rather than shared.
        if not isinstance(owner, str) or not 1 <= len(owner) <= 128:
            _logger.error("the remote authenticator returned an invalid owner")
            raise _ApiError("unauthorized", 401, "the bearer token is not valid")
        return owner

    def _owned(self, request: web.Request) -> _Session:
        sandbox_id = _wire.identifier(request.match_info["sandbox_id"], "session")
        session = self._sessions.get(sandbox_id)
        if session is None or session.owner != request[_OWNER]:
            raise _ApiError("not_found", 404, "the remote session does not exist")
        return session

    def _active(self, request: web.Request) -> _Session:
        session = self._owned(request)
        if session.closing is not None or not self._accepting:
            raise _ApiError("state", 409, "the remote session is closing")
        return session

    def _execution(self, request: web.Request, session: _Session) -> _Execution:
        execution_id = _wire.identifier(request.match_info["execution_id"], "execution")
        execution = session.executions.get(execution_id)
        if execution is None:
            raise _ApiError("not_found", 404, "the remote execution does not exist")
        return execution

    async def _health(self, _: web.Request) -> web.Response:
        return web.json_response(
            {
                "protocol": _wire.PROTOCOL_VERSION,
                "accepting": self._accepting,
                "sessions": self.open_sessions,
                "max_sessions": self._max_sessions,
                "unreconciled": len(self._unreconciled),
            }
        )

    async def _capabilities(self, _: web.Request) -> web.Response:
        report = await self._backend.discover()
        capabilities = dict(report.capabilities)
        for capability in _NOT_PROXIED:
            capabilities[capability] = CapabilityEvidence(
                CapabilityState.UNSUPPORTED, "not carried by the remote protocol"
            )
        served = BackendReport(
            report.name,
            report.available,
            capabilities,
            (*report.limitations, "workloads run on the remote server's backend host"),
            report.error,
        )
        return web.json_response(_wire.encode_backend_report(served))

    async def _create_session(self, request: web.Request) -> web.Response:
        owner: str = request[_OWNER]
        key = request.headers.get("Idempotency-Key", "")
        if _wire.IDEMPOTENCY_KEY.fullmatch(key) is None:
            raise _wire.WireError("Idempotency-Key must be 16 to 128 URL-safe characters")
        body = _wire.fields(await _body(request), "session request", "policy")
        policy = _wire.decode_policy(body["policy"])
        digest = _wire.digest(body)
        async with self._admission_lock:
            task = self._pending.get((owner, key))
            if task is not None:
                existing = await self._journal.operation(owner, key)
                if existing is None or existing.digest != digest:
                    raise _ApiError(
                        "conflict", 409, "the idempotency key was used for another policy"
                    )
            if task is None:
                existing = await self._journal.operation(owner, key)
                if existing is None:
                    if not self._accepting:
                        raise _ApiError("state", 409, "the remote server is shutting down")
                    if self.open_sessions >= self._max_sessions:
                        raise _ApiError("capacity", 503, "the remote server is at capacity")
                    sandbox_id = uuid.uuid4().hex
                    self._preparing.add(sandbox_id)
                    try:
                        await self._journal.begin_operation(owner, key, digest, sandbox_id)
                    except BaseException:
                        self._preparing.discard(sandbox_id)
                        raise
                    task = asyncio.create_task(self._prepare(owner, key, sandbox_id, policy))
                    self._pending[(owner, key)] = task

                    def finished(completed: asyncio.Task[_wire.JSON]) -> None:
                        self._pending.pop((owner, key), None)
                        if completed.cancelled():
                            _logger.warning(
                                "remote session preparation %s was cancelled", sandbox_id
                            )
                        elif (error := completed.exception()) is not None:
                            _logger.warning(
                                "remote session preparation %s failed: %s",
                                sandbox_id,
                                type(error).__name__,
                            )

                    task.add_done_callback(finished)
                elif existing.digest != digest:
                    raise _ApiError(
                        "conflict", 409, "the idempotency key was used for another policy"
                    )
                else:
                    return _replay(existing.response)
        response = await asyncio.shield(task)
        return web.json_response(response)

    async def _reconcile_admission(self, request: web.Request) -> web.Response:
        owner: str = request[_OWNER]
        key = request.match_info["key"]
        if _wire.IDEMPOTENCY_KEY.fullmatch(key) is None:
            raise _wire.WireError("the operation key must be 16 to 128 URL-safe characters")
        body = _wire.fields(await _body(request), "session request", "policy")
        _wire.decode_policy(body["policy"])
        digest = _wire.digest(body)
        deadline = asyncio.get_running_loop().time() + self._termination.cleanup_deadline
        async with self._admission_lock:
            operation = await self._journal.operation(owner, key)
            if operation is None:
                sandbox_id = uuid.uuid4().hex
                await self._journal.begin_operation(owner, key, digest, sandbox_id)
                await self._journal.finish_operation(
                    owner,
                    key,
                    "failed",
                    {
                        "error": {"type": "state", "message": "the admission was reconciled"},
                        "status": 409,
                    },
                )
                await self._journal.set_session(sandbox_id, "closed", "admission not accepted")
                return web.json_response({"released": True})
            if operation.digest != digest:
                raise _ApiError("conflict", 409, "the idempotency key was used for another policy")
            sandbox_id = operation.session
            pending = self._pending.get((owner, key))
        if sandbox_id is None:
            raise TerminationVerificationError("the accepted admission has no session identity")
        if pending is not None:
            interrupted = await wait_until(pending, deadline)
            if not pending.done():
                raise_combined(
                    "remote admission reconciliation cancelled or incomplete",
                    interrupted,
                    TerminationVerificationError("remote session preparation is still running"),
                )
            if interrupted is not None:
                raise interrupted
            try:
                pending.result()
            except asyncio.CancelledError:
                raise
            except BaseException as error:
                _logger.warning(
                    "remote admission %s failed before reconciliation: %s",
                    sandbox_id,
                    type(error).__name__,
                )
        session = self._sessions.get(sandbox_id)
        if session is not None:
            if session.owner != owner:
                raise _ApiError("not_found", 404, "the remote session does not exist")
            await self._close_session(session, deadline=deadline)
        record = await self._journal.session(sandbox_id)
        if record is None or record.owner != owner or record.state != "closed":
            raise TerminationVerificationError(
                "remote admission resource release has not been verified"
            )
        return web.json_response({"released": True})

    async def _prepare(
        self, owner: str, key: str, sandbox_id: str, policy: SandboxPolicy
    ) -> _wire.JSON:
        backend_session: BackendSession | None = None
        try:
            if self._admission is not None:
                await self._admission.admit(RemoteAdmissionRequest(owner, policy))
            allocation_token = secrets.token_hex(32)
            await self._journal.begin_recovery(
                sandbox_id, _recovery_backend(self._backend), allocation_token
            )

            async def record(resource: RecoveryResource) -> None:
                await self._journal.record_resource(sandbox_id, resource)

            backend_session = await self._backend.prepare_recoverable(
                RecoverablePreparationRequest(
                    policy, sandbox_id, RecoveryContext(allocation_token, record)
                )
            )
            await self._journal.recovery_ready(sandbox_id)
        except asyncio.CancelledError as error:
            # Possibly allocated resources stay journaled and are reconciled later.
            if backend_session is not None:
                self._sessions[sandbox_id] = _Session(
                    sandbox_id,
                    owner,
                    policy,
                    backend_session,
                    asyncio.get_running_loop().time(),
                )
            interrupted = {"type": "backend", "message": "session preparation was interrupted"}
            reason = "session preparation was interrupted"
            self._unreconciled[sandbox_id] = reason
            try:
                await self._journal.finish_operation(
                    owner, key, "failed", {"error": interrupted, "status": 503}
                )
                await self._journal.set_session(sandbox_id, "unreconciled", reason)
            except BaseException as journal_error:
                raise_with_cleanup(
                    "preparation cancellation and journal update failed", error, journal_error
                )
            raise
        except BaseException as error:
            retained = _preparation_session(error) or backend_session
            if retained is not None:
                self._sessions[sandbox_id] = _Session(
                    sandbox_id,
                    owner,
                    policy,
                    retained,
                    asyncio.get_running_loop().time(),
                )
            status, body = _failure_body(error)
            body["status"] = status
            uncertain = (
                retained is not None
                or contains_uncertain_termination(error)
                or isinstance(error, BaseExceptionGroup)
            )
            reason = "preparation cleanup could not be verified"
            if uncertain:
                self._unreconciled[sandbox_id] = reason
            try:
                await self._journal.finish_operation(owner, key, "failed", body)
                if uncertain:
                    await self._journal.set_session(sandbox_id, "unreconciled", reason)
                else:
                    await self._journal.set_session(sandbox_id, "closed", "preparation failed")
            except BaseException as journal_error:
                self._unreconciled[sandbox_id] = (
                    f"preparation journal update failed: {type(journal_error).__name__}"
                )
                raise_with_cleanup("preparation and journal update failed", error, journal_error)
            raise
        finally:
            self._preparing.discard(sandbox_id)
        session = _Session(
            sandbox_id,
            owner,
            policy,
            backend_session,
            asyncio.get_running_loop().time() + self._lease,
        )
        self._sessions[sandbox_id] = session
        if not self._accepting:
            failure: BaseException = SandboxStateError(
                "the remote server closed during session preparation"
            )
            try:
                await self._close_session(session)
            except BaseException as cleanup:
                failure = BaseExceptionGroup(
                    "remote preparation and cleanup failed",
                    [
                        TerminationVerificationError(
                            "remote preparation cleanup could not be verified"
                        ),
                        failure,
                        cleanup,
                    ],
                )
            status, body = _failure_body(failure)
            body["status"] = status
            try:
                await self._journal.finish_operation(owner, key, "failed", body)
            except BaseException as journal_error:
                raise_with_cleanup(
                    "preparation shutdown and journal update failed", failure, journal_error
                )
            raise failure
        response: _wire.JSON = {
            "session": sandbox_id,
            "lease_seconds": self._lease,
            "workspace_path": backend_session.workspace_path,
        }
        await self._journal.set_session(sandbox_id, "open")
        await self._journal.finish_operation(owner, key, "completed", response)
        return response

    async def _heartbeat(self, request: web.Request) -> web.Response:
        session = self._active(request)
        session.lease_deadline = asyncio.get_running_loop().time() + self._lease
        return web.json_response({"lease_seconds": self._lease})

    async def _delete_session(self, request: web.Request) -> web.Response:
        sandbox_id = _wire.identifier(request.match_info["sandbox_id"], "session")
        session = self._sessions.get(sandbox_id)
        if session is None:
            record = await self._journal.session(sandbox_id)
            if record is None or record.owner != request[_OWNER] or record.state != "closed":
                raise _ApiError("not_found", 404, "the remote session does not exist")
            return web.json_response({})
        if session.owner != request[_OWNER]:
            raise _ApiError("not_found", 404, "the remote session does not exist")
        await self._close_session(session)
        return web.json_response({})

    async def _create_execution(self, request: web.Request) -> web.Response:
        session = self._active(request)
        body = _wire.fields(await _body(request), "execution request", "execution", "request")
        execution_id = _wire.identifier(body["execution"], "execution")
        execution_request = _wire.decode_request(body["request"])
        digest = _wire.digest(body)
        async with session.lock:
            if session.closing is not None or not self._accepting:
                raise _ApiError("state", 409, "the remote session is closing")
            if execution_id in session.tombstones:
                raise _ApiError("conflict", 409, "the execution was already terminated")
            execution = session.executions.get(execution_id)
            if execution is None:
                self._admit_execution(session)
                execution = _Execution(
                    execution_id,
                    digest,
                    execution_request,
                    asyncio.Queue(session.policy.output_queue_chunks),
                )
                execution.created = asyncio.create_task(self._create(session, execution))
                session.executions[execution_id] = execution
            elif execution.digest != digest:
                raise _ApiError("conflict", 409, "the execution ID was used for another request")
        created = execution.created
        if created is None:
            raise _ApiError("state", 409, "the execution has no allocation")
        boundary = await asyncio.shield(created)
        return web.json_response({"name": boundary.name})

    @staticmethod
    def _admit_execution(session: _Session) -> None:
        running = sum(
            1
            for item in session.executions.values()
            if item.termination is None
            or not item.termination.done()
            or item.termination.cancelled()
            or item.termination.exception() is not None
        )
        if running >= session.policy.max_concurrent_executions:
            raise _ApiError("capacity", 503, "the session is at max_concurrent_executions")

    async def _create(self, session: _Session, execution: _Execution) -> Boundary:
        await self._journal.begin_boundary(session.sandbox_id, execution.execution_id)

        def register(boundary: Boundary) -> None:
            if execution.boundary is not None and execution.boundary is not boundary:
                raise SandboxBackendError("backend attempted to replace an owned boundary")
            execution.boundary = boundary

        boundary = await session.backend.create_boundary(
            BoundaryCreationRequest(
                execution.request, session.sandbox_id, execution.execution_id, register
            )
        )
        await self._record_boundary(session, execution, boundary)
        return boundary

    async def _record_boundary(
        self, session: _Session, execution: _Execution, boundary: Boundary
    ) -> None:
        if (
            execution.boundary is not boundary
            or boundary.sandbox_id != session.sandbox_id
            or boundary.execution_id != execution.execution_id
        ):
            raise SandboxBackendError("backend returned an unregistered or foreign boundary")
        await self._journal.record_boundary(
            session.sandbox_id,
            execution.execution_id,
            session.backend.recovery_boundary_kind(),
            boundary.name,
            boundary.boundary_id,
        )

    async def _environment(self, request: web.Request) -> web.Response:
        session = self._active(request)
        environment = await session.backend.artifact_environment()
        return web.json_response({"environment": dict(environment)})

    async def _check_environment(self, request: web.Request) -> web.Response:
        session = self._active(request)
        body = _wire.fields(await _body(request), "environment check", "environment")
        await session.backend.check_restore_environment(
            RestoreEnvironmentRequest(_wire.decode_environment(body["environment"]))
        )
        return web.json_response({})

    def _running_boundary(self, execution: _Execution) -> Boundary:
        started = execution.started
        if (
            execution.boundary is None
            or started is None
            or not started.done()
            or started.cancelled()
            or started.exception() is not None
            or execution.termination is not None
        ):
            raise _ApiError("state", 409, "the execution is not running")
        return execution.boundary

    async def _usage(self, request: web.Request) -> web.Response:
        session = self._active(request)
        boundary = self._running_boundary(self._execution(request, session))
        usage = await session.backend.boundary_usage(boundary)
        return web.json_response(_wire.encode_usage(usage))

    async def _checkpoint_execution(self, request: web.Request) -> web.StreamResponse:
        session = self._active(request)
        execution = self._execution(request, session)
        body = _wire.fields(await _body(request), "checkpoint request", "leave_running")
        leave_running = body["leave_running"]
        if type(leave_running) is not bool:
            raise _wire.WireError("leave_running must be a boolean")
        async with session.lock:
            if session.closing is not None or not self._accepting:
                raise _ApiError("state", 409, "the remote session is closing")
            boundary = self._running_boundary(execution)
            transfer = asyncio.create_task(
                self._send_checkpoint(request, session, execution, boundary, leave_running),
                name=f"isolattice-remote-checkpoint-{execution.execution_id}",
            )
            execution.checkpoint_transfers.add(transfer)

            def finished(task: asyncio.Task[web.StreamResponse]) -> None:
                execution.checkpoint_transfers.discard(task)
                self._observe_task(task)

            transfer.add_done_callback(finished)
        return await asyncio.shield(transfer)

    async def _send_checkpoint(
        self,
        request: web.Request,
        session: _Session,
        execution: _Execution,
        boundary: Boundary,
        leave_running: bool,
    ) -> web.StreamResponse:
        staging = await stage(None, owned_staging=execution.checkpoint_staging)
        response: web.StreamResponse | None = None
        failure: BaseException | None = None
        final_chunk = b""
        try:
            archive = staging / "checkpoint"
            await session.backend.checkpoint(
                BoundaryCheckpointRequest(boundary, archive, leave_running=leave_running)
            )
            size, digest = await run_owned(asyncio.to_thread(_wire.file_digest, archive))
            if not 0 < size <= MAX_ARTIFACT_BYTES:
                raise SandboxArtifactError("the checkpoint is empty or exceeds the transfer limit")
            response = web.StreamResponse(
                headers={DIGEST_HEADER: digest, "Content-Type": "application/octet-stream"}
            )
            response.content_length = size
            opening = asyncio.create_task(asyncio.to_thread(archive.open, "rb"))
            opened = await settle(opening)
            if opened.error is not None:
                raise_combined("checkpoint archive open failed", opened.error, opened.interrupted)
            handle = opening.result()
            transfer_failure: BaseException | None = None
            try:
                if opened.interrupted is not None:
                    raise opened.interrupted
                await response.prepare(request)
                chunk = await run_owned(asyncio.to_thread(handle.read, _TRANSFER_CHUNK))
                while chunk:
                    following = await run_owned(asyncio.to_thread(handle.read, _TRANSFER_CHUNK))
                    if not following:
                        final_chunk = chunk
                        break
                    await response.write(chunk)
                    chunk = following
            except BaseException as error:
                transfer_failure = error
            closed = await settle(asyncio.create_task(asyncio.to_thread(handle.close)))
            raise_combined(
                "checkpoint transfer and file close failed",
                transfer_failure,
                closed.error,
                closed.interrupted,
            )
        except BaseException as error:
            failure = error
        cleanup = await settle(asyncio.create_task(unstage(staging)))
        if cleanup.error is None:
            execution.checkpoint_staging.discard(staging)
        transport = request.transport
        if (
            (failure is not None or cleanup.error is not None or cleanup.interrupted is not None)
            and response is not None
            and response.prepared
            and transport is not None
        ):
            transport.close()
        raise_combined(
            "checkpoint export and staging cleanup failed",
            failure,
            cleanup.error,
            cleanup.interrupted,
        )
        assert response is not None
        await response.write(final_chunk)
        await response.write_eof()
        return response

    async def _restore_execution(self, request: web.Request) -> web.Response:
        session = self._active(request)
        execution_id = _wire.identifier(request.match_info["execution_id"], "execution")
        expected = request.headers.get(DIGEST_HEADER, "")
        if SHA256.fullmatch(expected) is None:
            raise _wire.WireError(f"{DIGEST_HEADER} must be a lowercase SHA-256 digest")
        length = request.content_length
        if length is None or not 0 < length <= MAX_ARTIFACT_BYTES:
            raise _wire.WireError("a checkpoint upload needs a Content-Length within its limit")
        unknown = set(request.query) - {"keep_connections"}
        flag = request.query.getall("keep_connections", [])
        if unknown or len(flag) > 1 or any(value != "true" for value in flag):
            raise _wire.WireError("a restore accepts only keep_connections=true")
        keep_connections = bool(flag)
        digest = ("restore-keep:" if keep_connections else "restore:") + expected
        async with session.lock:
            if session.closing is not None or not self._accepting:
                raise _ApiError("state", 409, "the remote session is closing")
            if execution_id in session.tombstones:
                raise _ApiError("conflict", 409, "the execution was already terminated")
            execution = session.executions.get(execution_id)
            if execution is not None:
                if execution.digest != digest:
                    raise _ApiError(
                        "conflict", 409, "the execution ID was used for another request"
                    )
                upload = False
            else:
                self._admit_execution(session)
                execution = _Execution(
                    execution_id,
                    digest,
                    ExecutionRequest(argv=(_wire.RESTORED_ARGV,)),
                    asyncio.Queue(session.policy.output_queue_chunks),
                )
                session.executions[execution_id] = execution
                upload = True
                execution.upload = asyncio.create_task(
                    self._receive_checkpoint(
                        request, session, execution, expected, length, keep_connections
                    ),
                    name=f"isolattice-remote-upload-{execution_id}",
                )
                execution.upload.add_done_callback(self._observe_task)
        if upload:
            assert execution.upload is not None
            await asyncio.shield(execution.upload)
        created = execution.created
        if created is None:
            raise _ApiError("state", 409, "the checkpoint upload is still in progress")
        boundary = await asyncio.shield(created)
        return web.json_response({"name": boundary.name})

    async def _receive_checkpoint(
        self,
        request: web.Request,
        session: _Session,
        execution: _Execution,
        expected: str,
        length: int,
        keep_connections: bool,
    ) -> None:
        staging = await stage(None, owned_staging=execution.checkpoint_staging)
        execution.staging = staging
        execution.checkpoint_staging.discard(staging)
        archive = staging / "checkpoint"
        try:
            hasher = hashlib.sha256()
            size = 0
            handle = await asyncio.to_thread(archive.open, "xb")
            try:
                async for chunk in request.content.iter_chunked(_TRANSFER_CHUNK):
                    size += len(chunk)
                    if size > length:
                        raise _wire.WireError("the checkpoint upload exceeds its Content-Length")
                    hasher.update(chunk)
                    await asyncio.to_thread(handle.write, chunk)
            finally:
                await asyncio.to_thread(handle.close)
            if size != length or hasher.hexdigest() != expected:
                raise _wire.WireError("the uploaded checkpoint does not match its digest")
            async with session.lock:
                if execution.termination is not None:
                    raise _ApiError("state", 409, "the execution was terminated during upload")
                execution.created = asyncio.create_task(
                    self._restore(session, execution, archive, keep_connections)
                )
        except BaseException as error:
            cleanup = await settle(asyncio.create_task(unstage(staging)))
            if cleanup.error is None:
                execution.staging = None
            async with session.lock:
                if (
                    cleanup.error is None
                    and execution.termination is None
                    and execution.created is None
                ):
                    session.executions.pop(execution.execution_id, None)
            raise_with_cleanup(
                "checkpoint upload and staging cleanup failed",
                error,
                cleanup.error,
                cleanup.interrupted,
            )

    async def _restore(
        self, session: _Session, execution: _Execution, archive: Path, keep_connections: bool
    ) -> Boundary:
        await self._journal.begin_boundary(session.sandbox_id, execution.execution_id)

        def register(boundary: Boundary) -> None:
            if execution.boundary is not None and execution.boundary is not boundary:
                raise SandboxBackendError("backend attempted to replace an owned boundary")
            execution.boundary = boundary

        if keep_connections:
            boundary = await session.backend.restore_boundary(
                BoundaryRestoreRequest(
                    archive,
                    session.sandbox_id,
                    execution.execution_id,
                    register,
                    keep_connections=True,
                )
            )
        else:
            boundary = await session.backend.restore_boundary(
                BoundaryRestoreRequest(
                    archive, session.sandbox_id, execution.execution_id, register
                )
            )
        await self._record_boundary(session, execution, boundary)
        return boundary

    async def _start_execution(self, request: web.Request) -> web.Response:
        session = self._active(request)
        execution = self._execution(request, session)
        async with session.lock:
            if session.closing is not None or not self._accepting:
                raise _ApiError("state", 409, "the remote session is closing")
            created = execution.created
            if (
                created is None
                or not created.done()
                or created.cancelled()
                or created.exception() is not None
            ):
                raise _ApiError("state", 409, "the execution has no allocated boundary")
            if execution.termination is not None:
                raise _ApiError("state", 409, "the execution is being terminated")
            if execution.attached is not None:
                raise _ApiError("conflict", 409, "the execution output is already attached")
            if execution.started is None:
                execution.started = asyncio.create_task(self._start(session, execution))
            started = execution.started
        await asyncio.shield(started)
        if execution.ticket is not None:
            self._tickets.pop(execution.ticket, None)
        ticket = secrets.token_urlsafe(32)
        execution.ticket = ticket
        self._tickets[ticket] = _Ticket(
            session.owner,
            session.sandbox_id,
            execution.execution_id,
            asyncio.get_running_loop().time() + _TICKET_SECONDS,
        )
        return web.json_response({"ticket": ticket})

    async def _start(self, session: _Session, execution: _Execution) -> None:
        boundary = execution.boundary
        if boundary is None:
            raise SandboxBackendError("the backend did not register the execution boundary")
        process = await session.backend.start_boundary(
            BoundaryStartRequest(boundary, execution.request)
        )
        execution.process = process
        if process.stdout is None or process.stderr is None:
            raise SandboxBackendError("backend attach process did not provide output pipes")
        if execution.request.stdin is not None and process.stdin is None:
            raise SandboxBackendError("backend attach process did not provide stdin")
        execution.driver = asyncio.create_task(self._drive(session, execution, process))

    async def _drive(
        self, session: _Session, execution: _Execution, process: asyncio.subprocess.Process
    ) -> None:
        boundary = execution.boundary
        stdout, stderr = process.stdout, process.stderr
        if boundary is None or stdout is None or stderr is None:
            raise SandboxBackendError("the execution was started without its pipes")

        async def pump(reader: asyncio.StreamReader, channel: int) -> None:
            while chunk := await reader.read(CHUNK_SIZE):
                await execution.frames.put((channel, chunk))

        try:
            async with asyncio.TaskGroup() as group:
                group.create_task(pump(stdout, CHANNEL_STDOUT))
                group.create_task(pump(stderr, CHANNEL_STDERR))
                client_exit_code = await root_exit(process)
                await session.backend.workload_exited(boundary)
            execution.exit_code = await session.backend.exit_code(
                ExitCodeRequest(boundary, client_exit_code)
            )
        except Exception as error:
            execution.failure = error
            await execution.frames.put((CHANNEL_FAILED, b""))
            return
        await execution.frames.put((CHANNEL_EXIT, struct.pack(">q", execution.exit_code)))

    async def _attach(self, request: web.Request) -> web.StreamResponse:
        token = request.headers.get(TICKET_HEADER, "")
        ticket = self._tickets.get(token)
        loop = asyncio.get_running_loop()
        if ticket is None:
            raise _ApiError("unauthorized", 401, "the attach ticket is not valid")
        if ticket.deadline < loop.time():
            await self._expire_ticket(token, ticket)
            raise _ApiError("unauthorized", 401, "the attach ticket is not valid")
        del self._tickets[token]
        session = self._sessions.get(ticket.sandbox_id)
        if session is None or session.owner != ticket.owner or session.closing is not None:
            raise _ApiError("not_found", 404, "the remote session does not exist")
        execution = session.executions.get(ticket.execution_id)
        if execution is None or execution.attached is not None or execution.process is None:
            raise _ApiError("state", 409, "the execution cannot be attached")
        execution.ticket = None
        socket = web.WebSocketResponse(max_msg_size=MAX_FRAME, heartbeat=20.0)
        execution.attached = socket
        terminal_sent = asyncio.Event()
        sender: asyncio.Task[None] | None = None
        failure: BaseException | None = None
        try:
            await socket.prepare(request)
            sender = asyncio.create_task(self._send_frames(socket, execution, terminal_sent))
            # The receiver ends when either side closes; an early client disconnect
            # leaves the sender waiting for frames, so it is cancelled below.
            await self._receive_frames(socket, execution, execution.process)
        except BaseException as error:
            failure = error

        async def cleanup(execution: _Execution) -> None:
            if not terminal_sent.is_set() and execution.failure is None:
                execution.failure = SandboxBackendError("the remote attach connection was lost")
            async with session.lock:
                self._start_execution_termination(session, execution, session.policy.termination)
            if sender is not None:
                sender.cancel()
                outcome = await settle(sender)
                if outcome.error is not None and not isinstance(
                    outcome.error, asyncio.CancelledError
                ):
                    _logger.warning("remote attach sender failed: %s", type(outcome.error).__name__)
                    if execution.failure is not None and execution.failure.__cause__ is None:
                        execution.failure.__cause__ = outcome.error
            await socket.close()

        cleaned = await settle(asyncio.create_task(cleanup(execution)))
        if failure is not None:
            raise_with_cleanup(
                "remote attach and cleanup failed", failure, cleaned.error, cleaned.interrupted
            )
        raise_combined("remote attach cleanup failed", cleaned.error, cleaned.interrupted)
        return socket

    @staticmethod
    async def _send_frames(
        socket: web.WebSocketResponse, execution: _Execution, terminal_sent: asyncio.Event
    ) -> None:
        while True:
            channel, data = await execution.frames.get()
            await socket.send_bytes(bytes((channel,)) + data)
            if channel in (CHANNEL_EXIT, CHANNEL_FAILED):
                terminal_sent.set()
                await socket.close()
                return

    @staticmethod
    async def _receive_frames(
        socket: web.WebSocketResponse,
        execution: _Execution,
        process: asyncio.subprocess.Process,
    ) -> None:
        stdin = process.stdin if execution.request.stdin is not None else None
        async for message in socket:
            if message.type is not WSMsgType.BINARY or not message.data:
                await socket.close(code=1003)
                return
            data = bytes(message.data)
            if stdin is None or execution.stdin_failed:
                continue
            try:
                if data[0] == CHANNEL_STDIN:
                    stdin.write(data[1:])
                    await stdin.drain()
                elif data[0] == CHANNEL_STDIN_EOF:
                    stdin.close()
                    await stdin.wait_closed()
                    stdin = None
            except (BrokenPipeError, ConnectionResetError):
                execution.stdin_failed = True

    async def _exit_code(self, request: web.Request) -> web.Response:
        execution = self._execution(request, self._owned(request))
        if execution.failure is not None:
            raise execution.failure
        if execution.stdin_failed:
            raise SandboxExecutionError("workload closed stdin before input was delivered")
        if execution.exit_code is None:
            raise _ApiError("state", 409, "the workload has not exited")
        return web.json_response({"exit_code": execution.exit_code})

    async def _terminate_execution(self, request: web.Request) -> web.Response:
        session = self._owned(request)
        execution_id = _wire.identifier(request.match_info["execution_id"], "execution")
        body = _wire.fields(await _body(request), "termination request", "policy")
        policy = _wire.decode_termination_policy(body["policy"])
        async with session.lock:
            execution = session.executions.get(execution_id)
            if execution is None:
                session.tombstones.add(execution_id)
                report = TerminationReport(
                    f"{session.sandbox_id}/{execution_id}",
                    0,
                    0,
                    "terminated",
                    True,
                    ("no boundary was allocated",),
                )
                return web.json_response(_wire.encode_report(report))
            termination = self._start_execution_termination(session, execution, policy)
        deadline = asyncio.get_running_loop().time() + min(
            policy.cleanup_deadline, self._termination.cleanup_deadline
        )
        interrupted = await wait_until(termination, deadline)
        if not termination.done():
            raise_combined(
                "remote execution termination cancelled or incomplete",
                interrupted,
                TerminationVerificationError("remote execution termination is still running"),
            )
        outcome = await settle(termination)
        raise_combined(
            "remote execution termination cancelled or failed",
            interrupted,
            outcome.interrupted,
            outcome.error,
        )
        report = termination.result()
        return web.json_response(
            _wire.encode_report(_remote_report(report, f"{session.sandbox_id}/{execution_id}"))
        )

    async def _force_execution(self, request: web.Request) -> web.Response:
        self._execution(request, self._owned(request)).force.set()
        return web.json_response({})

    def _start_execution_termination(
        self, session: _Session, execution: _Execution, policy: TerminationPolicy
    ) -> asyncio.Task[TerminationReport]:
        task = execution.termination
        if task is None or (task.done() and (task.cancelled() or task.exception() is not None)):
            task = asyncio.create_task(
                self._terminate(session, execution, policy),
                name=f"isolattice-remote-execution-{execution.execution_id}-cleanup",
            )
            task.add_done_callback(self._observe_task)
            execution.termination = task
        return task

    async def _expire_ticket(self, token: str, ticket: _Ticket) -> None:
        session = self._sessions.get(ticket.sandbox_id)
        if session is None:
            self._tickets.pop(token, None)
            return
        async with session.lock:
            if self._tickets.get(token) is not ticket:
                return
            del self._tickets[token]
            execution = session.executions.get(ticket.execution_id)
            if execution is None or execution.ticket != token or execution.attached is not None:
                return
            execution.ticket = None
            if execution.failure is None:
                execution.failure = SandboxBackendError("the remote attach ticket expired")
            self._start_execution_termination(session, execution, session.policy.termination)

    async def _terminate(
        self, session: _Session, execution: _Execution, policy: TerminationPolicy
    ) -> TerminationReport:
        failures: list[BaseException] = []
        if execution.upload is not None:
            upload = await settle(execution.upload)
            if upload.interrupted is not None:
                failures.append(upload.interrupted)
            if upload.error is not None and contains_uncertain_termination(upload.error):
                failures.append(upload.error)
        for transfer in tuple(execution.checkpoint_transfers):
            settled = await settle(transfer)
            if settled.interrupted is not None:
                failures.append(settled.interrupted)
        for task in (execution.started, execution.created, execution.driver):
            if task is not None and not task.done():
                task.cancel()
            if task is not None:
                settled = await settle(task)
                if settled.interrupted is not None:
                    failures.append(settled.interrupted)
                if settled.error is not None and contains_uncertain_termination(settled.error):
                    failures.append(settled.error)
        if execution.ticket is not None:
            self._tickets.pop(execution.ticket, None)
        process = execution.process
        drains: list[asyncio.Task[bool]] = []
        if process is not None:
            drains.extend(
                asyncio.create_task(discard_remaining(reader))
                for reader in (process.stdout, process.stderr)
                if reader is not None
            )
            if process.stdin is not None:
                try:
                    process.stdin.close()
                except OSError as error:
                    failures.append(error)
        report = execution.verified_termination
        if execution.boundary is not None and report is None:
            try:
                report = _require_terminated(
                    await session.backend.terminate(
                        BoundaryTerminationRequest(execution.boundary, policy, execution.force)
                    ),
                    execution.boundary.boundary_id,
                )
                execution.verified_termination = report
            except BaseException as error:
                failures.append(error)
        elif execution.boundary is None:
            report = TerminationReport(
                execution.execution_id, 0, 0, "terminated", True, ("no boundary was allocated",)
            )
        if process is not None:
            try:
                await reap_attach(process)
            except BaseException as error:
                failures.append(error)
        if drains:
            try:
                async with asyncio.timeout(_DRAIN_TIMEOUT):
                    drained = await asyncio.gather(*drains, return_exceptions=True)
                failures.extend(item for item in drained if isinstance(item, BaseException))
            except TimeoutError:
                failures.append(
                    SandboxBackendError("backend output pipes did not close during cleanup")
                )
        if execution.attached is not None:
            try:
                await execution.attached.close()
            except BaseException as error:
                failures.append(error)
        if execution.staging is not None:
            try:
                await run_owned(unstage(execution.staging))
                execution.staging = None
            except BaseException as error:
                failures.append(error)
        for staging in tuple(execution.checkpoint_staging):
            try:
                await run_owned(unstage(staging))
                execution.checkpoint_staging.discard(staging)
            except BaseException as error:
                failures.append(error)
        raise_combined("remote boundary cleanup failed", *failures)
        if report is None:
            raise SandboxBackendError("the backend returned no termination report")
        return report

    def _start_session_close(self, session: _Session) -> asyncio.Task[None]:
        if session.closing is None or (
            session.closing.done()
            and (session.closing.cancelled() or session.closing.exception() is not None)
        ):
            session.closing_started = asyncio.get_running_loop().time()
            session.closing = asyncio.create_task(
                self._finish_session(session),
                name=f"isolattice-remote-session-{session.sandbox_id}-cleanup",
            )
            session.closing.add_done_callback(self._observe_task)
        return session.closing

    async def _close_session(self, session: _Session, *, deadline: float | None = None) -> None:
        task = self._start_session_close(session)
        if deadline is None:
            deadline = asyncio.get_running_loop().time() + self._termination.cleanup_deadline
        interrupted = await wait_until(task, deadline)
        if not task.done():
            reason = "remote session cleanup is still running"
            self._unreconciled[session.sandbox_id] = reason
            raise_combined(
                "remote session close cancelled or incomplete",
                interrupted,
                TerminationVerificationError(reason),
            )
        outcome = await settle(task)
        raise_combined(
            "remote session close cancelled or failed",
            interrupted,
            outcome.interrupted,
            outcome.error,
        )

    async def _finish_session(self, session: _Session) -> None:
        failures: list[BaseException] = []
        cleanup_failures: list[BaseException] = []
        terminations: list[asyncio.Task[TerminationReport]] = []
        released_recorded = False
        if not session.backend_closed:
            try:
                await self._journal.set_session(session.sandbox_id, "closing")
                await self._journal.set_session(session.sandbox_id, "cleanup_pending")
            except BaseException as error:
                failures.append(error)
        async with session.lock:
            terminations.extend(
                self._start_execution_termination(session, execution, session.policy.termination)
                for execution in session.executions.values()
            )
        for termination in terminations:
            settled = await settle(termination)
            if settled.error is not None:
                cleanup_failures.append(settled.error)
            if settled.interrupted is not None:
                failures.append(settled.interrupted)
        if not cleanup_failures and not session.backend_closed:
            try:
                await session.backend.close()
                session.backend_closed = True
            except BaseException as error:
                cleanup_failures.append(error)
        failures.extend(cleanup_failures)
        if not cleanup_failures and session.backend_closed:
            try:
                await self._journal.set_session(session.sandbox_id, "released")
                released_recorded = True
            except BaseException as error:
                failures.append(error)
        if not failures:
            try:
                await self._journal.set_session(session.sandbox_id, "closed")
            except BaseException as error:
                failures.append(error)
        if failures:
            reason = f"session cleanup failed: {type(failures[0]).__name__}"
            self._unreconciled[session.sandbox_id] = reason
            if not released_recorded:
                try:
                    await self._journal.set_session(session.sandbox_id, "unreconciled", reason)
                except BaseException as error:
                    failures.append(error)
        else:
            self._unreconciled.pop(session.sandbox_id, None)
            self._sessions.pop(session.sandbox_id, None)
            for key, ticket in list(self._tickets.items()):
                if ticket.sandbox_id == session.sandbox_id:
                    del self._tickets[key]
        raise_combined("remote session cleanup failed", *failures)

    async def _reconcile_record(self, record: SessionRecord) -> None:
        if record.state != "released":
            try:
                evidence = await self._journal.recovery(record.sandbox_id)
                if evidence is not None and evidence.backend != _recovery_backend(self._backend):
                    raise TerminationVerificationError(
                        "remote recovery evidence belongs to a different backend"
                    )
                if evidence is None:
                    # The recovery row is committed before the backend is first contacted.
                    reports: tuple[TerminationReport, ...] = ()
                else:
                    reports = await self._backend.reconcile_recoverable(
                        RecoverableReconciliationRequest(
                            record.sandbox_id, self._termination, evidence
                        )
                    )
                for report in reports:
                    _require_terminated(report, report.boundary_id)
            except Exception as error:
                reason = f"reconciliation failed: {type(error).__name__}"
                self._unreconciled[record.sandbox_id] = reason
                try:
                    await self._journal.set_session(record.sandbox_id, "unreconciled", reason)
                except BaseException as journal_error:
                    raise_with_cleanup(
                        "reconciliation and journal update failed", error, journal_error
                    )
                _logger.warning("remote session %s is unreconciled: %s", record.sandbox_id, reason)
                return
            detail = (
                "preparation stopped before backend allocation"
                if evidence is None
                else f"reconciled {len(reports)} boundaries"
            )
        else:
            detail = "release verified"
        try:
            if record.state != "released":
                await self._journal.set_session(record.sandbox_id, "released", detail)
            await self._journal.set_session(record.sandbox_id, "closed", detail)
        except BaseException as error:
            self._unreconciled[record.sandbox_id] = (
                f"reconciliation journal update failed: {type(error).__name__}"
            )
            raise
        self._unreconciled.pop(record.sandbox_id, None)

    async def _reconcile_batch(self, *, prune: bool) -> None:
        deadline = asyncio.get_running_loop().time() + self._termination.cleanup_deadline
        records = await self._journal.unfinished_sessions()
        previously_owned = set(self._reconciliations)
        pending = iter(
            record
            for record in records
            if record.sandbox_id not in self._sessions
            and record.sandbox_id not in self._preparing
            and record.sandbox_id not in previously_owned
        )
        for record in records:
            if (
                record.sandbox_id not in self._sessions
                and record.sandbox_id not in self._preparing
                and record.sandbox_id not in previously_owned
            ):
                self._unreconciled.setdefault(record.sandbox_id, "session reconciliation pending")
        failures: list[BaseException] = []
        exhausted = False
        while True:
            for sandbox_id, task in tuple(self._reconciliations.items()):
                if task.done():
                    del self._reconciliations[sandbox_id]
                    try:
                        task.result()
                    except BaseException as error:
                        failures.append(error)
            while not exhausted and len(self._reconciliations) < self._max_sessions:
                record = next(pending, None)
                if record is None:
                    exhausted = True
                    break
                task = asyncio.create_task(
                    self._reconcile_record(record),
                    name=f"isolattice-remote-reconcile-{record.sandbox_id}",
                )
                task.add_done_callback(self._observe_task)
                self._reconciliations[record.sandbox_id] = task
            if not self._reconciliations:
                break
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                break
            done, _ = await asyncio.wait(
                tuple(self._reconciliations.values()),
                timeout=remaining,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if not done:
                break
        if prune:
            await self._journal.prune(time.time() - _JOURNAL_RETENTION)
        raise_combined("remote reconciliation failed", *failures)

    def _start_reconciliation(self, *, prune: bool = False) -> asyncio.Task[None]:
        task = self._reconciliation_task
        if task is None or task.done():
            task = asyncio.create_task(
                self._reconcile_batch(prune=prune), name="isolattice-remote-reconciliation"
            )
            task.add_done_callback(self._observe_task)
            self._reconciliation_task = task
        return task

    async def _maintain(self) -> None:
        loop = asyncio.get_running_loop()
        next_reconcile = loop.time() + _RECONCILE_INTERVAL
        while True:
            await asyncio.sleep(_MAINTENANCE_INTERVAL)
            now = loop.time()
            for key, ticket in list(self._tickets.items()):
                if ticket.deadline < now:
                    await self._expire_ticket(key, ticket)
            for session in list(self._sessions.values()):
                if session.lease_deadline < now and (
                    session.closing is None or (session.closing.done() and now >= next_reconcile)
                ):
                    _logger.warning("remote session %s lease expired", session.sandbox_id)
                    self._start_session_close(session)
                if (
                    session.closing is not None
                    and not session.closing.done()
                    and session.closing_started is not None
                    and now - session.closing_started >= self._termination.cleanup_deadline
                    and session.sandbox_id not in self._unreconciled
                ):
                    self._unreconciled[session.sandbox_id] = (
                        "remote session cleanup is still running"
                    )
                    _logger.warning(
                        "remote session %s cleanup is still running", session.sandbox_id
                    )
            if now >= next_reconcile:
                next_reconcile = now + _RECONCILE_INTERVAL
                self._start_reconciliation(prune=True)


@dataclass(frozen=True, slots=True)
class UnreconciledSession:
    """A journaled session whose resource release could not be verified.

    Attributes:
        sandbox_id: The remote session identifier, also used in backend resource names.
        owner: The authenticated owner the session belongs to.
        detail: The recorded reason; exception types only, never workload data.
    """

    sandbox_id: str
    owner: str
    detail: str | None


async def _with_journal[T](
    journal: str | os.PathLike[str], action: Callable[[Journal], Awaitable[T]]
) -> T:
    store = Journal(Path(journal))
    await store.open()
    try:
        result = await action(store)
    except BaseException as error:
        try:
            await store.close()
        except BaseException as cleanup:
            raise_with_cleanup("journal operation and close failed", error, cleanup)
        raise
    await store.close()
    return result


@dataclass(frozen=True, slots=True)
class UnreconciledSessionsRequest:
    """The journal :func:`unreconciled_sessions` inspects.

    Attributes:
        journal: The journal file the server was configured with.

    Raises:
        TypeError: If ``journal`` is not a path.
        ValueError: If ``journal`` is empty.
    """

    journal: str | os.PathLike[str]

    def __post_init__(self) -> None:
        if not isinstance(self.journal, (str, os.PathLike)):
            raise TypeError("journal must be a path")
        if not os.fspath(self.journal):
            raise ValueError("journal must not be empty")


async def unreconciled_sessions(
    request: UnreconciledSessionsRequest, /
) -> tuple[UnreconciledSession, ...]:
    """List the sessions a stopped server could not prove released.

    Opening the journal takes its exclusive ownership lock, so stop the server first.

    Args:
        request: The journal file the server was configured with.

    Returns:
        The unreconciled sessions, oldest first.

    Raises:
        SandboxBackendError: If the journal is owned by a running server, uses an
            unsupported schema or fails its storage checks.
    """

    async def find(store: Journal) -> tuple[UnreconciledSession, ...]:
        return tuple(
            UnreconciledSession(record.sandbox_id, record.owner, record.detail)
            for record in await store.unfinished_sessions()
            if record.state == "unreconciled"
        )

    if not isinstance(request, UnreconciledSessionsRequest):
        raise TypeError("request must be an UnreconciledSessionsRequest")
    return await _with_journal(request.journal, find)


@dataclass(frozen=True, slots=True)
class UnreconciledSessionResolution:
    """An operator's verified release of one unreconciled session.

    Attributes:
        journal: The journal file the server was configured with.
        sandbox_id: The session to resolve.
        evidence: How the release was verified, for example the inventory commands
            run; 1 to 1024 printable characters. Do not include secrets.

    Raises:
        TypeError: If a field has the wrong type.
    """

    journal: str | os.PathLike[str]
    sandbox_id: str
    evidence: str = field(repr=False)

    def __post_init__(self) -> None:
        if not isinstance(self.journal, (str, os.PathLike)) or not os.fspath(self.journal):
            raise TypeError("journal must be a non-empty path")
        if not isinstance(self.sandbox_id, str) or not self.sandbox_id:
            raise TypeError("sandbox_id must be a non-empty string")
        if not isinstance(self.evidence, str):
            raise TypeError("evidence must be a string")


async def resolve_unreconciled_session(resolution: UnreconciledSessionResolution, /) -> None:
    """Close an unreconciled session after independently verifying its release.

    This only updates the journal; it never contacts or deletes backend resources.
    The previous state, its detail and the evidence are kept in a permanent audit
    record. Opening the journal takes its exclusive ownership lock, so stop the
    server first.

    Args:
        resolution: The journal, session and verification evidence.

    Raises:
        TypeError: If ``resolution`` is not an :class:`UnreconciledSessionResolution`.
        ValueError: If the evidence is empty, too long or not printable.
        SandboxBackendError: If the session is missing or not unreconciled, or the
            journal is owned by a running server or fails its storage checks.
    """
    if not isinstance(resolution, UnreconciledSessionResolution):
        raise TypeError("resolution must be an UnreconciledSessionResolution")

    async def resolve(store: Journal) -> None:
        await store.resolve(resolution.sandbox_id, resolution.evidence)

    await _with_journal(resolution.journal, resolve)


def _replay(response: _wire.JSON | None) -> web.Response:
    if response is None:
        raise _ApiError("state", 409, "the operation is still in progress")
    status = response.get("status")
    if isinstance(status, int) and "error" in response:
        return web.json_response({"error": response["error"]}, status=status)
    return web.json_response(response)
