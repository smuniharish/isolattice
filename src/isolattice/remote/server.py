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
import secrets
import ssl
import struct
import time
import uuid
from abc import abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Self, override

from aiohttp import WSMsgType, web

from .._artifacts import stage, unstage
from .._async import discard_remaining, raise_combined, reap_attach, root_exit, settle
from ..backend import Backend, BackendSession, Boundary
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
    import os
    from collections.abc import Mapping
    from types import TracebackType

    from aiohttp.typedefs import Handler, Middleware

__all__ = ["Authenticator", "RemoteAdmission", "RemoteServer", "TokenAuthenticator"]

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


class Authenticator(ExtensionPoint):
    """Maps a presented bearer token to the owner it authenticates."""

    @abstractmethod
    async def authenticate(self, token: str) -> str | None:
        """Return the owner of ``token``, or ``None`` if it is not valid.

        Owners partition every session; one owner can never see another's. The
        server rejects the request if the owner is not a string of 1 to 128
        characters, and fails closed if this method raises.
        """


class TokenAuthenticator(Authenticator):
    """Authenticates static bearer tokens in constant time.

    Only SHA-256 digests of the tokens are retained.

    Args:
        tokens: Mapping of bearer token to owner name. Tokens must have at least 32
            characters; owners must be 1 to 128 characters.

    Raises:
        TypeError: If ``tokens`` is not a string mapping.
        ValueError: If it is empty or a token or owner is malformed.
    """

    def __init__(self, tokens: Mapping[str, str]) -> None:
        if not hasattr(tokens, "items"):
            raise TypeError("tokens must be a mapping of token to owner")
        digests: list[tuple[bytes, str]] = []
        for token, owner in tokens.items():
            if not isinstance(token, str) or not isinstance(owner, str):
                raise TypeError("tokens must map string tokens to string owners")
            if len(token) < 32:
                raise ValueError("remote tokens must have at least 32 characters")
            if not 1 <= len(owner) <= 128:
                raise ValueError("token owners must have 1 to 128 characters")
            digests.append((hashlib.sha256(token.encode()).digest(), owner))
        if not digests:
            raise ValueError("at least one remote token is required")
        self._digests = tuple(digests)

    @override
    async def authenticate(self, token: str) -> str | None:
        presented = hashlib.sha256(token.encode()).digest()
        owner: str | None = None
        for digest, candidate in self._digests:
            if hmac.compare_digest(digest, presented):
                owner = candidate
        return owner


class RemoteAdmission(ExtensionPoint):
    """Server-side policy admission, applied before any backend allocation."""

    @abstractmethod
    async def admit(self, owner: str, policy: SandboxPolicy) -> None:
        """Accept ``policy`` for ``owner`` or raise ``SandboxCapabilityError``."""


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


def _classify(error: BaseException) -> tuple[str, int, str, TerminationReport | None]:
    if isinstance(error, BaseExceptionGroup):
        leaves = list(error.exceptions)
        for leaf in leaves:
            if isinstance(leaf, TerminationVerificationError):
                return _classify(leaf)
        for leaf in leaves:
            if isinstance(leaf, (SandboxError, _ApiError, _wire.WireError)):
                return _classify(leaf)
    match error:
        case _ApiError():
            return error.kind, error.status, str(error), None
        case _wire.WireError():
            return "invalid", 400, str(error), None
        case TerminationVerificationError():
            return "verification", 500, str(error), error.report
        case SandboxTerminationError():
            return "termination", 500, str(error), error.report
        case SandboxCapabilityError():
            return "capability", 422, str(error), None
        case SandboxArtifactError():
            return "artifact", 422, str(error), None
        case SandboxStateError():
            return "state", 409, str(error), None
        case SandboxExecutionError():
            return "execution", 422, str(error), None
        case SandboxError():
            return "backend", 502, str(error), None
        case _:
            return "backend", 500, "the remote server failed; see its logs", None


def _failure_body(error: BaseException) -> tuple[int, _wire.JSON]:
    kind, status, message, report = _classify(error)
    if status == 500 and kind == "backend":
        _logger.error("remote request failed", exc_info=error)
    detail: _wire.JSON = {"type": kind, "message": message[: _wire.MAX_NOTE_LENGTH]}
    if report is not None:
        detail["report"] = _wire.encode_report(report)
    return status, {"error": detail}


async def _body(request: web.Request) -> object:
    try:
        return json.loads(await request.read())
    except ValueError as error:
        raise _wire.WireError("the request body must be JSON") from error


class RemoteServer:
    """Serves one backend to authenticated remote clients.

    Use it as an async context manager; leaving it terminates and closes every
    session. Without ``ssl_context`` the server only binds a loopback address.

    Args:
        backend: The server-side backend every remote session runs on.
        authenticator: Maps bearer tokens to owners.
        journal: SQLite file recording operations and owned sessions. Keep it on
            durable storage; a restarted server reconciles the sessions it lists.
        host: Address to bind.
        port: TCP port; ``0`` picks a free port, see :attr:`url`.
        ssl_context: Server TLS context; require client certificates in it for mTLS.
        admission: Optional server-side policy admission.
        max_sessions: Maximum concurrently open sessions.
        lease_seconds: Sessions without a heartbeat for this long are terminated.
        termination: Termination policy for lease expiry, shutdown and reconciliation.

    Raises:
        TypeError: If an argument has the wrong type.
        ValueError: If a limit is out of range or a non-loopback bind has no TLS.
    """

    def __init__(
        self,
        backend: Backend,
        authenticator: Authenticator,
        *,
        journal: str | os.PathLike[str],
        host: str = "127.0.0.1",
        port: int = 0,
        ssl_context: ssl.SSLContext | None = None,
        admission: RemoteAdmission | None = None,
        max_sessions: int = 16,
        lease_seconds: float = 30.0,
        termination: TerminationPolicy | None = None,
    ) -> None:
        if not isinstance(backend, Backend):
            raise TypeError("backend must be a Backend")
        if not isinstance(authenticator, Authenticator):
            raise TypeError("authenticator must be an Authenticator")
        if admission is not None and not isinstance(admission, RemoteAdmission):
            raise TypeError("admission must be a RemoteAdmission")
        if ssl_context is not None and not isinstance(ssl_context, ssl.SSLContext):
            raise TypeError("ssl_context must be an ssl.SSLContext")
        if not isinstance(host, str) or not host:
            raise TypeError("host must be a non-empty string")
        if ssl_context is None and not _is_loopback(host):
            raise ValueError("a remote server bound beyond loopback requires ssl_context")
        if type(port) is not int or not 0 <= port <= 65535:
            raise ValueError("port must be an integer from 0 to 65535")
        if type(max_sessions) is not int or max_sessions < 1:
            raise ValueError("max_sessions must be a positive integer")
        if not isinstance(lease_seconds, (int, float)) or not 3.0 <= lease_seconds <= 3600.0:
            raise ValueError("lease_seconds must be between 3 and 3600 seconds")
        if termination is not None and not isinstance(termination, TerminationPolicy):
            raise TypeError("termination must be a TerminationPolicy")
        self._backend = backend
        self._authenticator = authenticator
        self._admission = admission
        self._journal = Journal(Path(journal))
        self._host = host
        self._port = port
        self._ssl = ssl_context
        self._max_sessions = max_sessions
        self._lease = float(lease_seconds)
        self._termination = termination if termination is not None else TerminationPolicy()
        self._sessions: dict[str, _Session] = {}
        self._pending: dict[tuple[str, str], asyncio.Task[_wire.JSON]] = {}
        self._preparing: set[str] = set()
        self._tickets: dict[str, _Ticket] = {}
        self._unreconciled: dict[str, str] = {}
        self._admission_lock = asyncio.Lock()
        self._runner: web.AppRunner | None = None
        self._maintenance: asyncio.Task[None] | None = None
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
        """Sessions currently open or being created, as reported by ``/v1/health``."""
        return len(self._sessions) + len(self._pending)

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
        if self._runner is not None:
            raise SandboxStateError("the remote server is already running")
        await self._journal.open()
        try:
            await self._journal.fail_interrupted_operations(
                {
                    "error": {"type": "backend", "message": "the remote server restarted"},
                    "status": 503,
                }
            )
            await self._reconcile_lost()
            application = web.Application(
                client_max_size=_MAX_BODY, middlewares=[self._middleware()]
            )
            self._routes(application)
            runner = web.AppRunner(application, handle_signals=False, access_log=None)
            await runner.setup()
            try:
                site = web.TCPSite(runner, self._host, self._port, ssl_context=self._ssl)
                await site.start()
            except BaseException:
                await runner.cleanup()
                raise
            self._runner = runner
        except BaseException:
            await self._journal.close()
            raise
        address = runner.addresses[0]
        host = address[0]
        if ":" in host:
            host = f"[{host}]"
        self._url = f"{'https' if self._ssl is not None else 'http'}://{host}:{address[1]}"
        self._accepting = True
        self._maintenance = asyncio.create_task(self._maintain(), name="isolattice-remote-leases")

    async def close(self) -> None:
        """Stop serving, terminate every session and close the journal."""
        runner, self._runner = self._runner, None
        if runner is None:
            return
        self._accepting = False
        failures: list[BaseException] = []
        if self._maintenance is not None:
            self._maintenance.cancel()
            await asyncio.gather(self._maintenance, return_exceptions=True)
        for pending in list(self._pending.values()):
            # An interrupted preparation stays journaled and is reconciled on restart.
            pending.cancel()
            await settle(pending)
        for session in list(self._sessions.values()):
            closed = await settle(asyncio.ensure_future(self._close_session(session)))
            if closed.error is not None:
                failures.append(closed.error)
        try:
            await runner.cleanup()
        except BaseException as error:
            failures.append(error)
        await self._journal.close()
        self._url = None
        raise_combined("remote server shutdown failed", *failures)

    def _routes(self, application: web.Application) -> None:
        session = "/v1/sessions/{sandbox_id}"
        execution = session + "/executions/{execution_id}"
        application.add_routes(
            [
                web.get("/v1/health", self._health),
                web.get("/v1/capabilities", self._capabilities),
                web.post("/v1/sessions", self._create_session),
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
            except Exception as error:
                status, body = _failure_body(error)
                return web.json_response(body, status=status)

        return guard

    async def _owner(self, request: web.Request) -> str:
        header = request.headers.get("Authorization", "")
        scheme, _, token = header.partition(" ")
        if scheme != "Bearer" or not token or len(token) > 4096:
            raise _ApiError("unauthorized", 401, "a bearer token is required")
        owner = await self._authenticator.authenticate(token)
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
            if task is None:
                existing = await self._journal.operation(owner, key)
                if existing is None:
                    if not self._accepting:
                        raise _ApiError("state", 409, "the remote server is shutting down")
                    if len(self._sessions) + len(self._pending) >= self._max_sessions:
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
                    task.add_done_callback(lambda _: self._pending.pop((owner, key), None))
                elif existing.digest != digest:
                    raise _ApiError(
                        "conflict", 409, "the idempotency key was used for another policy"
                    )
                else:
                    return _replay(existing.response)
        response = await asyncio.shield(task)
        return web.json_response(response)

    async def _prepare(
        self, owner: str, key: str, sandbox_id: str, policy: SandboxPolicy
    ) -> _wire.JSON:
        try:
            if self._admission is not None:
                await self._admission.admit(owner, policy)
            backend_session = await self._backend.prepare(policy, sandbox_id)
        except asyncio.CancelledError:
            # Possibly allocated resources stay journaled and are reconciled later.
            interrupted = {"type": "backend", "message": "session preparation was interrupted"}
            await self._journal.finish_operation(
                owner, key, "failed", {"error": interrupted, "status": 503}
            )
            raise
        except BaseException as error:
            status, body = _failure_body(error)
            body["status"] = status
            await self._journal.finish_operation(owner, key, "failed", body)
            await self._journal.set_session(sandbox_id, "closed", "preparation failed")
            raise
        finally:
            self._preparing.discard(sandbox_id)
        self._sessions[sandbox_id] = _Session(
            sandbox_id,
            owner,
            policy,
            backend_session,
            asyncio.get_running_loop().time() + self._lease,
        )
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
        session = self._owned(request)
        await asyncio.shield(self._close_session(session))
        return web.json_response({})

    async def _create_execution(self, request: web.Request) -> web.Response:
        session = self._active(request)
        body = _wire.fields(await _body(request), "execution request", "execution", "request")
        execution_id = _wire.identifier(body["execution"], "execution")
        execution_request = _wire.decode_request(body["request"])
        digest = _wire.digest(body)
        async with session.lock:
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
            if item.termination is None or not item.termination.done()
        )
        if running >= session.policy.max_concurrent_executions:
            raise _ApiError("capacity", 503, "the session is at max_concurrent_executions")

    async def _create(self, session: _Session, execution: _Execution) -> Boundary:
        def register(boundary: Boundary) -> None:
            if execution.boundary is not None and execution.boundary is not boundary:
                raise SandboxBackendError("backend attempted to replace an owned boundary")
            execution.boundary = boundary

        return await session.backend.create_boundary(
            execution.request, session.sandbox_id, execution.execution_id, register
        )

    async def _environment(self, request: web.Request) -> web.Response:
        session = self._active(request)
        environment = await session.backend.artifact_environment()
        return web.json_response({"environment": dict(environment)})

    async def _check_environment(self, request: web.Request) -> web.Response:
        session = self._active(request)
        body = _wire.fields(await _body(request), "environment check", "environment")
        await session.backend.check_restore_environment(
            _wire.decode_environment(body["environment"])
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
        boundary = self._running_boundary(execution)
        staging = await stage(None)
        try:
            archive = staging / "checkpoint"
            await session.backend.checkpoint(boundary, archive, leave_running=leave_running)
            size, digest = await asyncio.to_thread(_wire.file_digest, archive)
            if size > MAX_ARTIFACT_BYTES:
                raise SandboxArtifactError("the checkpoint exceeds the remote transfer limit")
            response = web.StreamResponse(
                headers={DIGEST_HEADER: digest, "Content-Type": "application/octet-stream"}
            )
            response.content_length = size
            handle = await asyncio.to_thread(archive.open, "rb")
            try:
                await response.prepare(request)
                while chunk := await asyncio.to_thread(handle.read, _TRANSFER_CHUNK):
                    await response.write(chunk)
            finally:
                await asyncio.to_thread(handle.close)
            await response.write_eof()
            return response
        finally:
            await unstage(staging)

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
        if upload:
            await self._receive_checkpoint(
                request, session, execution, expected, length, keep_connections
            )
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
        staging = await stage(None)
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
                execution.staging = staging
                execution.created = asyncio.create_task(
                    self._restore(session, execution, archive, keep_connections)
                )
        except BaseException:
            async with session.lock:
                if execution.termination is None and execution.created is None:
                    session.executions.pop(execution.execution_id, None)
            await unstage(staging)
            raise

    async def _restore(
        self, session: _Session, execution: _Execution, archive: Path, keep_connections: bool
    ) -> Boundary:
        def register(boundary: Boundary) -> None:
            if execution.boundary is not None and execution.boundary is not boundary:
                raise SandboxBackendError("backend attempted to replace an owned boundary")
            execution.boundary = boundary

        if keep_connections:
            return await session.backend.restore_boundary(
                archive, session.sandbox_id, execution.execution_id, register, keep_connections=True
            )
        return await session.backend.restore_boundary(
            archive, session.sandbox_id, execution.execution_id, register
        )

    async def _start_execution(self, request: web.Request) -> web.Response:
        session = self._active(request)
        execution = self._execution(request, session)
        async with session.lock:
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
        process = await session.backend.start_boundary(boundary, execution.request)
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
            execution.exit_code = await session.backend.exit_code(boundary, client_exit_code)
        except Exception as error:
            execution.failure = error
            await execution.frames.put((CHANNEL_FAILED, b""))
            return
        await execution.frames.put((CHANNEL_EXIT, struct.pack(">q", execution.exit_code)))

    async def _attach(self, request: web.Request) -> web.StreamResponse:
        ticket = self._tickets.pop(request.headers.get(TICKET_HEADER, ""), None)
        loop = asyncio.get_running_loop()
        if ticket is None or ticket.deadline < loop.time():
            raise _ApiError("unauthorized", 401, "the attach ticket is not valid")
        session = self._sessions.get(ticket.sandbox_id)
        if session is None or session.owner != ticket.owner or session.closing is not None:
            raise _ApiError("not_found", 404, "the remote session does not exist")
        execution = session.executions.get(ticket.execution_id)
        if execution is None or execution.attached is not None or execution.process is None:
            raise _ApiError("state", 409, "the execution cannot be attached")
        execution.ticket = None
        socket = web.WebSocketResponse(max_msg_size=MAX_FRAME, heartbeat=20.0)
        execution.attached = socket
        await socket.prepare(request)
        sender = asyncio.create_task(self._send_frames(socket, execution))
        try:
            # The receiver ends when either side closes; an early client disconnect
            # leaves the sender waiting for frames, so it is cancelled below.
            await self._receive_frames(socket, execution, execution.process)
        finally:
            sender.cancel()
            await asyncio.gather(sender, return_exceptions=True)
            await socket.close()
        return socket

    @staticmethod
    async def _send_frames(socket: web.WebSocketResponse, execution: _Execution) -> None:
        while True:
            channel, data = await execution.frames.get()
            await socket.send_bytes(bytes((channel,)) + data)
            if channel in (CHANNEL_EXIT, CHANNEL_FAILED):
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
                    execution_id, 0, 0, "terminated", True, ("no boundary was allocated",)
                )
                return web.json_response(_wire.encode_report(report))
            if execution.termination is None:
                execution.termination = asyncio.create_task(
                    self._terminate(session, execution, policy)
                )
            termination = execution.termination
        report = await asyncio.shield(termination)
        return web.json_response(_wire.encode_report(report))

    async def _force_execution(self, request: web.Request) -> web.Response:
        self._execution(request, self._owned(request)).force.set()
        return web.json_response({})

    async def _terminate(
        self, session: _Session, execution: _Execution, policy: TerminationPolicy
    ) -> TerminationReport:
        failures: list[BaseException] = []
        for task in (execution.started, execution.created, execution.driver):
            if task is not None and not task.done():
                task.cancel()
            if task is not None:
                await settle(task)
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
        report: TerminationReport | None = None
        if execution.boundary is not None:
            try:
                report = await session.backend.terminate(
                    execution.boundary, policy, execution.force
                )
            except BaseException as error:
                failures.append(error)
        else:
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
                    await asyncio.gather(*drains, return_exceptions=True)
            except TimeoutError:
                failures.append(
                    SandboxBackendError("backend output pipes did not close during cleanup")
                )
        if execution.attached is not None:
            await execution.attached.close()
        if execution.staging is not None:
            staging, execution.staging = execution.staging, None
            try:
                await unstage(staging)
            except BaseException as error:
                failures.append(error)
        raise_combined("remote boundary cleanup failed", *failures)
        if report is None:
            raise SandboxBackendError("the backend returned no termination report")
        return report

    async def _close_session(self, session: _Session) -> None:
        if session.closing is None:
            session.closing = asyncio.create_task(self._finish_session(session))
        await asyncio.shield(session.closing)

    async def _finish_session(self, session: _Session) -> None:
        failures: list[BaseException] = []
        async with session.lock:
            for execution in session.executions.values():
                termination = execution.termination
                if termination is None or (
                    termination.done()
                    and (termination.cancelled() or termination.exception() is not None)
                ):
                    termination = asyncio.create_task(
                        self._terminate(session, execution, session.policy.termination)
                    )
                    execution.termination = termination
                settled = await settle(termination)
                if settled.error is not None:
                    failures.append(settled.error)
        if not failures:
            try:
                await session.backend.close()
            except BaseException as error:
                failures.append(error)
        self._sessions.pop(session.sandbox_id, None)
        for key, ticket in list(self._tickets.items()):
            if ticket.sandbox_id == session.sandbox_id:
                del self._tickets[key]
        if failures:
            reason = str(failures[0])[: _wire.MAX_NOTE_LENGTH] or type(failures[0]).__name__
            self._unreconciled[session.sandbox_id] = reason
            await self._journal.set_session(session.sandbox_id, "unreconciled", reason)
        else:
            await self._journal.set_session(session.sandbox_id, "closed")
        raise_combined("remote session cleanup failed", *failures)

    async def _reconcile_lost(self) -> None:
        for record in await self._journal.unfinished_sessions():
            if record.sandbox_id in self._sessions or record.sandbox_id in self._preparing:
                continue
            try:
                reports = await self._backend.reconcile(record.sandbox_id, self._termination)
            except Exception as error:
                reason = str(error)[: _wire.MAX_NOTE_LENGTH] or type(error).__name__
                self._unreconciled[record.sandbox_id] = reason
                await self._journal.set_session(record.sandbox_id, "unreconciled", reason)
                _logger.warning("remote session %s is unreconciled: %s", record.sandbox_id, reason)
                continue
            self._unreconciled.pop(record.sandbox_id, None)
            await self._journal.set_session(
                record.sandbox_id, "closed", f"reconciled {len(reports)} boundaries"
            )

    async def _maintain(self) -> None:
        loop = asyncio.get_running_loop()
        next_reconcile = loop.time() + _RECONCILE_INTERVAL
        while True:
            await asyncio.sleep(_MAINTENANCE_INTERVAL)
            now = loop.time()
            for key, ticket in list(self._tickets.items()):
                if ticket.deadline < now:
                    del self._tickets[key]
            for session in list(self._sessions.values()):
                if session.closing is None and session.lease_deadline < now:
                    _logger.warning("remote session %s lease expired", session.sandbox_id)
                    try:
                        await self._close_session(session)
                    except Exception:
                        _logger.exception(
                            "remote session %s could not be released", session.sandbox_id
                        )
            if now >= next_reconcile:
                next_reconcile = now + _RECONCILE_INTERVAL
                try:
                    await self._reconcile_lost()
                    await self._journal.prune(time.time() - _JOURNAL_RETENTION)
                except Exception:
                    _logger.exception("remote session reconciliation failed")


def _replay(response: _wire.JSON | None) -> web.Response:
    if response is None:
        raise _ApiError("state", 409, "the operation is still in progress")
    status = response.get("status")
    if isinstance(status, int) and "error" in response:
        return web.json_response({"error": response["error"]}, status=status)
    return web.json_response(response)
