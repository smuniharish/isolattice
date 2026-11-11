"""Remote protocol contract tests over loopback.

The server proxies a lifecycle test double that runs host processes; these tests
verify the protocol, ownership, idempotency and cleanup, not isolation.
"""

from __future__ import annotations

import pytest

# BSD jobs take aiohttp from OS packages, which can predate the remote extra's floor.
pytest.importorskip("aiohttp", minversion="3.14.5")

import asyncio
import base64
import contextlib
import datetime
import hashlib
import hmac
import ipaddress
import ssl
import uuid
from typing import TYPE_CHECKING, Any, override

import aiohttp
from hypothesis import given
from hypothesis import strategies as st

from isolattice import (
    BackendReport,
    Capability,
    CapabilityEvidence,
    CapabilityState,
    EgressRule,
    ExecutionRequest,
    LocalArtifactStore,
    NetworkAccess,
    ResourceBudget,
    ResourceUsage,
    Sandbox,
    SandboxArtifactError,
    SandboxBackendError,
    SandboxCapabilityError,
    SandboxPolicy,
    SandboxTimeoutError,
    TerminationPolicy,
    TerminationReport,
    TerminationVerificationError,
)
from isolattice.backend import Backend, Boundary
from isolattice.remote import (
    Authenticator,
    EndpointStatus,
    LeastLoadedPlacement,
    LowestLatencyPlacement,
    PlacementStrategy,
    PriorityPlacement,
    RemoteAdmission,
    RemoteBackend,
    RemoteEndpoint,
    RemoteServer,
    RoundRobinPlacement,
    TokenAuthenticator,
    _wire,
)
from isolattice.remote._journal import Journal
from isolattice.testing import (
    ConformanceError,
    check_authenticator,
    check_placement_strategy,
)
from tests.unit.test_async_runtime import FakeSession, request
from tests.unit.test_runtime_artifacts import WorkspaceSession

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Callable, Mapping, Sequence
    from pathlib import Path

ALICE = "a" * 40
BOB = "b" * 40
QUICK = TerminationPolicy(graceful_timeout=0.5, cleanup_deadline=10.0)


class ClosingSession(FakeSession):
    def __init__(self) -> None:
        super().__init__()
        self.closed = 0

    @override
    async def close(self) -> None:
        self.closed += 1


class ServedBackend(Backend):
    """Hands each remote session a fresh lifecycle test double."""

    def __init__(self) -> None:
        self.sessions: dict[str, ClosingSession] = {}
        self.reconciled: list[str] = []
        self.reconcile_error: Exception | None = None

    @override
    async def discover(self) -> BackendReport:
        return BackendReport(
            "served",
            True,
            {
                Capability.PROCESS_ISOLATION: CapabilityEvidence(
                    CapabilityState.UNSUPPORTED, "test double"
                )
            },
        )

    @override
    async def prepare(self, policy: SandboxPolicy, sandbox_id: str) -> ClosingSession:
        session = ClosingSession()
        self.sessions[sandbox_id] = session
        return session

    @override
    async def reconcile(
        self, sandbox_id: str, policy: TerminationPolicy
    ) -> tuple[TerminationReport, ...]:
        self.reconciled.append(sandbox_id)
        if self.reconcile_error is not None:
            raise self.reconcile_error
        return ()


class DenyNetwork(RemoteAdmission):
    @override
    async def admit(self, owner: str, policy: SandboxPolicy) -> None:
        if policy.network is not NetworkAccess.NONE:
            raise SandboxCapabilityError("this server only admits network-less sessions")


@contextlib.asynccontextmanager
async def serving(
    tmp_path: Path,
    backend: Backend | None = None,
    *,
    authenticator: Authenticator | None = None,
    **options: Any,
) -> AsyncGenerator[RemoteServer]:
    server = RemoteServer(
        backend if backend is not None else ServedBackend(),
        authenticator
        if authenticator is not None
        else TokenAuthenticator({ALICE: "alice", BOB: "bob"}),
        journal=tmp_path / f"journal-{uuid.uuid4().hex}.sqlite3",
        termination=QUICK,
        **options,
    )
    async with server:
        yield server


async def call(
    server: RemoteServer,
    method: str,
    path: str,
    body: object = None,
    *,
    token: str = ALICE,
    headers: dict[str, str] | None = None,
) -> tuple[int, Any]:
    async with (
        aiohttp.ClientSession() as http,
        http.request(
            method,
            server.url + path,
            json=body,
            headers={"Authorization": f"Bearer {token}", **(headers or {})},
        ) as response,
    ):
        return response.status, await response.json()


def policy_body(policy: SandboxPolicy | None = None) -> dict[str, object]:
    return {"policy": _wire.encode_policy(policy if policy is not None else SandboxPolicy())}


def key() -> dict[str, str]:
    return {"Idempotency-Key": uuid.uuid4().hex}


# Wire codecs


reports = st.builds(
    TerminationReport,
    st.from_regex(r"[a-z0-9/-]{1,64}", fullmatch=True),
    st.integers(0, 1000),
    st.integers(0, 1000),
    st.sampled_from(["terminated", "non_empty", "unknown"]),
    st.booleans(),
    st.lists(st.text(max_size=200), max_size=8).map(tuple),
)


@given(reports)
def test_report_codec_round_trips(report: TerminationReport) -> None:
    assert _wire.decode_report(_wire.encode_report(report)) == report


@given(
    st.integers(1, 10),
    st.floats(0, 100),
    st.floats(0.01, 100),
    st.floats(0.01, 1000),
)
def test_termination_policy_codec_round_trips(
    attempts: int, graceful: float, force: float, deadline: float
) -> None:
    policy = TerminationPolicy(
        attempts=attempts,
        graceful_timeout=graceful,
        force_timeout=force,
        cleanup_deadline=deadline,
    )
    assert _wire.decode_termination_policy(_wire.encode_termination_policy(policy)) == policy


def test_policy_and_request_codecs_round_trip() -> None:
    policy = SandboxPolicy(
        network=NetworkAccess.ALLOWLIST,
        egress_allowlist=(EgressRule("10.0.0.0/8", (443, 8443)), EgressRule("::1/128")),
        read_only_root=False,
        memory_bytes=1 << 28,
        cpu_cores=1.5,
        process_limit=64,
        instance_budget=ResourceBudget(memory_bytes=1 << 30),
        scratch_bytes=1 << 20,
        scratch_inodes=100,
        workspace=True,
        workspace_bytes=1 << 22,
        required_capabilities=(Capability.WORKSPACE, Capability.NETWORK_ALLOWLIST),
        execution_timeout=12.5,
        startup_timeout=60.0,
        max_concurrent_executions=2,
        output_queue_chunks=4,
        stdout_limit=0,
        stderr_limit=10,
        termination=QUICK,
    )
    assert _wire.decode_policy(_wire.encode_policy(policy)) == policy
    original = ExecutionRequest(
        argv=("python", "-c", "pass"),
        stdin=b"secret input",
        environment={"A": "1"},
        cwd="/work",
        timeout=3.0,
    )
    decoded = _wire.decode_request(_wire.encode_request(original))
    assert "secret input" not in str(_wire.encode_request(original))
    assert decoded.stdin == b""
    assert (decoded.argv, decoded.environment, decoded.cwd, decoded.timeout) == (
        original.argv,
        original.environment,
        original.cwd,
        original.timeout,
    )


@pytest.mark.parametrize(
    "mutate",
    [
        lambda body: body.update(extra=True),
        lambda body: body.pop("network"),
        lambda body: body.update(memory_bytes=True),
        lambda body: body.update(memory_bytes=-1),
        lambda body: body.update(network="EVERYWHERE"),
        lambda body: body.update(required_capabilities=["not-a-capability"]),
        lambda body: body.update(egress_allowlist=[{"cidr": "10.0.0.1/8"}]),
        lambda body: body.pop("workspace_bytes"),
        lambda body: body.update(workspace_bytes=4096),
        lambda body: body.update(workspace=True, workspace_bytes=0),
        lambda body: body.update(workspace=True, workspace_bytes="4096"),
    ],
)
def test_policy_decoder_rejects_malformed_input(mutate: Any) -> None:
    body = _wire.encode_policy(SandboxPolicy())
    mutate(body)
    with pytest.raises(_wire.WireError):
        _wire.decode_policy(body)


def test_identifiers_are_strict() -> None:
    assert _wire.identifier("0" * 32, "id") == "0" * 32
    for value in ("0" * 31, "G" * 32, "../" + "0" * 29, 7, None):
        with pytest.raises(_wire.WireError):
            _wire.identifier(value, "id")


# Authentication, journal and configuration


def test_token_authenticator() -> None:
    authenticator = TokenAuthenticator({ALICE: "alice", BOB: "bob"})
    assert asyncio.run(authenticator.authenticate(ALICE)) == "alice"
    assert asyncio.run(authenticator.authenticate(BOB)) == "bob"
    assert asyncio.run(authenticator.authenticate("c" * 40)) is None
    with pytest.raises(ValueError, match="32 characters"):
        TokenAuthenticator({"short": "alice"})
    with pytest.raises(ValueError, match="at least one"):
        TokenAuthenticator({})
    with pytest.raises(ValueError, match="owners"):
        TokenAuthenticator({ALICE: ""})


def test_journal_records_operations_and_sessions(tmp_path: Path) -> None:
    async def check() -> None:
        journal = Journal(tmp_path / "journal.sqlite3")
        await journal.open()
        try:
            session = uuid.uuid4().hex
            assert await journal.begin_operation("alice", "k" * 16, "d1", session) is None
            existing = await journal.begin_operation("alice", "k" * 16, "d2", "0" * 32)
            assert existing is not None
            assert (existing.digest, existing.state, existing.session) == (
                "d1",
                "accepted",
                session,
            )
            assert await journal.operation("bob", "k" * 16) is None
            [record] = await journal.unfinished_sessions()
            assert (record.sandbox_id, record.owner, record.state) == (
                session,
                "alice",
                "preparing",
            )
            await journal.fail_interrupted_operations({"error": {"type": "backend"}})
            failed = await journal.operation("alice", "k" * 16)
            assert failed is not None
            assert failed.state == "failed"
            await journal.set_session(session, "closed")
            assert await journal.unfinished_sessions() == ()
            await journal.prune(float("inf"))
            assert await journal.operation("alice", "k" * 16) is None
        finally:
            await journal.close()

    asyncio.run(check())


def test_configuration_is_validated(tmp_path: Path) -> None:
    authenticator = TokenAuthenticator({ALICE: "alice"})
    with pytest.raises(ValueError, match="ssl_context"):
        RemoteServer(ServedBackend(), authenticator, journal=tmp_path / "j", host="0.0.0.0")  # noqa: S104 - refused without TLS
    with pytest.raises(ValueError, match="lease_seconds"):
        RemoteServer(ServedBackend(), authenticator, journal=tmp_path / "j", lease_seconds=1)
    with pytest.raises(ValueError, match="https"):
        RemoteEndpoint("http://example.com", ALICE)
    with pytest.raises(ValueError, match="credentials"):
        RemoteEndpoint("https://user:pw@example.com", ALICE)
    with pytest.raises(ValueError, match="distinct"):
        RemoteBackend([RemoteEndpoint("https://a.test", ALICE)] * 2)
    assert ALICE not in repr(RemoteEndpoint("https://a.test", ALICE))


# Loopback protocol


def test_remote_run_streams_stdin_stdout_stderr_and_exit_code(tmp_path: Path) -> None:
    async def check() -> None:
        backend = ServedBackend()
        async with serving(tmp_path, backend) as server:
            remote = RemoteBackend([RemoteEndpoint(server.url, ALICE)])
            report = await remote.discover()
            assert report.available
            assert report.capabilities[Capability.SNAPSHOTS].state is CapabilityState.UNSUPPORTED
            async with (
                Sandbox(backend=remote) as sandbox,
                await sandbox.create(policy=SandboxPolicy(termination=QUICK)) as instance,
            ):
                result = await instance.run(
                    request(
                        "import sys; data=sys.stdin.buffer.read(); "
                        "sys.stdout.buffer.write(data[::-1] + b'x'*200000); "
                        "sys.stderr.buffer.write(b'warn'); sys.exit(5)",
                        stdin=b"remote input",
                    )
                )
                assert result.exit_code == 5
                assert result.stdout[:12] == b"tupni etomer"
                assert len(result.stdout) == 12 + 200000
                assert result.stderr == b"warn"
                assert result.termination.resources_released
                second = await instance.run(request("print('again')"))
                assert second.stdout.strip() == b"again"
            [session] = backend.sessions.values()
            assert session.terminations == 2
            assert session.closed == 1
            _, health = await call(server, "GET", "/v1/health")
            assert health["sessions"] == 0

    asyncio.run(check())


def test_remote_timeout_terminates_the_remote_boundary(tmp_path: Path) -> None:
    async def check() -> None:
        backend = ServedBackend()
        async with serving(tmp_path, backend) as server:
            remote = RemoteBackend([RemoteEndpoint(server.url, ALICE)])
            async with (
                Sandbox(backend=remote) as sandbox,
                await sandbox.create(policy=SandboxPolicy(termination=QUICK)) as instance,
            ):
                with pytest.raises(SandboxTimeoutError):
                    await instance.run(request("import time; time.sleep(60)", timeout=1.0))
            [session] = backend.sessions.values()
            assert session.terminations == 1
            assert all(process.returncode is not None for process in session.processes.values())

    asyncio.run(check())


def test_authentication_and_owner_isolation(tmp_path: Path) -> None:
    async def check() -> None:
        async with serving(tmp_path) as server:
            status, body = await call(server, "GET", "/v1/health", token="c" * 40)
            assert (status, body["error"]["type"]) == (401, "unauthorized")
            status, created = await call(
                server, "POST", "/v1/sessions", policy_body(), headers=key()
            )
            assert status == 200
            path = f"/v1/sessions/{created['session']}"
            status, body = await call(server, "POST", path + "/heartbeat", token=BOB)
            assert (status, body["error"]["type"]) == (404, "not_found")
            status, body = await call(server, "DELETE", path, token=BOB)
            assert status == 404
            status, body = await call(server, "POST", f"/v1/sessions/{'Z' * 32}/heartbeat")
            assert (status, body["error"]["type"]) == (400, "invalid")
            assert (await call(server, "DELETE", path))[0] == 200

    asyncio.run(check())


class ExpiringAuthenticator(Authenticator):
    """HMAC-signed ``owner.expiry.signature`` tokens, as a deployment might issue."""

    def __init__(self, secret: bytes, now: float = 1_000.0) -> None:
        self._secret = secret
        self.now = now

    def issue(self, owner: str, expires: float) -> str:
        payload = f"{owner}.{int(expires)}"
        return f"{payload}.{self._sign(payload)}"

    def _sign(self, payload: str) -> str:
        digest = hmac.new(self._secret, payload.encode(), hashlib.sha256).digest()
        return base64.urlsafe_b64encode(digest).decode().rstrip("=")

    @override
    async def authenticate(self, token: str) -> str | None:
        owner, _, rest = token.partition(".")
        expiry, _, signature = rest.partition(".")
        if not expiry.isdigit() or not hmac.compare_digest(
            signature, self._sign(f"{owner}.{expiry}")
        ):
            return None
        return owner if int(expiry) > self.now else None


class FixedOwner(Authenticator):
    def __init__(self, owner: object = None, error: Exception | None = None) -> None:
        self.owner = owner
        self.error = error

    @override
    async def authenticate(self, token: str) -> str | None:
        if self.error is not None:
            raise self.error
        return self.owner  # pyrefly: ignore[bad-return]


def test_custom_authenticator_conforms_and_partitions_owners(tmp_path: Path) -> None:
    async def check() -> None:
        auth = ExpiringAuthenticator(b"k" * 32)
        alice, bob = auth.issue("alice", 2_000), auth.issue("bob", 2_000)
        expired = auth.issue("alice", 500)
        forged = ExpiringAuthenticator(b"x" * 32).issue("alice", 2_000)
        await check_authenticator(auth, {alice: "alice", bob: "bob"}, [expired, forged, ""])
        with pytest.raises(ConformanceError):
            await check_authenticator(auth, {expired: "alice"}, [])
        with pytest.raises(ConformanceError):
            await check_authenticator(FixedOwner("alice"), {alice: "alice"}, [])
        with pytest.raises(TypeError):
            await check_authenticator(object(), {alice: "alice"}, [])
        with pytest.raises(ValueError, match="valid token"):
            await check_authenticator(auth, {}, [])
        backend = ServedBackend()
        async with serving(tmp_path, backend, authenticator=auth) as server:
            status, created = await call(
                server, "POST", "/v1/sessions", policy_body(), headers=key(), token=alice
            )
            assert status == 200
            path = f"/v1/sessions/{created['session']}"
            for token in (expired, forged):
                status, body = await call(server, "POST", path + "/heartbeat", token=token)
                assert (status, body["error"]["type"]) == (401, "unauthorized")
            assert (await call(server, "POST", path + "/heartbeat", token=bob))[0] == 404
            auth.now = 3_000
            assert (await call(server, "DELETE", path, token=alice))[0] == 401
            auth.now = 1_000
            assert (await call(server, "DELETE", path, token=alice))[0] == 200
            assert len(backend.sessions) == 1

    asyncio.run(check())


@pytest.mark.parametrize("owner", ["", "o" * 129, 7, b"alice"])
def test_malformed_authenticator_owner_is_refused(tmp_path: Path, owner: object) -> None:
    async def check() -> None:
        backend = ServedBackend()
        async with serving(tmp_path, backend, authenticator=FixedOwner(owner)) as server:
            status, body = await call(server, "POST", "/v1/sessions", policy_body(), headers=key())
            assert (status, body["error"]["type"]) == (401, "unauthorized")
            assert backend.sessions == {}

    asyncio.run(check())


def test_raising_authenticator_fails_closed(tmp_path: Path) -> None:
    async def check() -> None:
        backend = ServedBackend()
        failing = FixedOwner(error=RuntimeError("identity provider unavailable"))
        async with serving(tmp_path, backend, authenticator=failing) as server:
            status, body = await call(server, "POST", "/v1/sessions", policy_body(), headers=key())
            assert status == 500
            assert "identity provider" not in body["error"]["message"]
            assert backend.sessions == {}

    asyncio.run(check())


def test_session_creation_is_idempotent_per_owner(tmp_path: Path) -> None:
    async def check() -> None:
        backend = ServedBackend()
        async with serving(tmp_path, backend) as server:
            headers = key()
            first = await call(server, "POST", "/v1/sessions", policy_body(), headers=headers)
            again = await call(server, "POST", "/v1/sessions", policy_body(), headers=headers)
            assert first == again
            assert len(backend.sessions) == 1
            status, body = await call(
                server,
                "POST",
                "/v1/sessions",
                policy_body(SandboxPolicy(memory_bytes=1 << 20)),
                headers=headers,
            )
            assert (status, body["error"]["type"]) == (409, "conflict")
            # Keys are scoped by owner, so another owner gets its own session.
            other = await call(
                server, "POST", "/v1/sessions", policy_body(), headers=headers, token=BOB
            )
            assert other[0] == 200
            assert other[1]["session"] != first[1]["session"]
            status, body = await call(server, "POST", "/v1/sessions", policy_body())
            assert (status, body["error"]["type"]) == (400, "invalid")

    asyncio.run(check())


def test_admission_and_capacity_fail_over_to_another_endpoint(tmp_path: Path) -> None:
    async def check() -> None:
        busy, spare = ServedBackend(), ServedBackend()
        async with (
            serving(tmp_path, busy, max_sessions=1) as full,
            serving(tmp_path, spare, admission=DenyNetwork()) as strict,
        ):
            assert (await call(full, "POST", "/v1/sessions", policy_body(), headers=key()))[
                0
            ] == 200
            status, body = await call(full, "POST", "/v1/sessions", policy_body(), headers=key())
            assert (status, body["error"]["type"]) == (503, "capacity")
            remote = RemoteBackend(
                [RemoteEndpoint(full.url, ALICE), RemoteEndpoint(strict.url, ALICE)]
            )
            async with (
                Sandbox(backend=remote) as sandbox,
                await sandbox.create(policy=SandboxPolicy(termination=QUICK)) as instance,
            ):
                result = await instance.run(request("print('placed')"))
                assert result.stdout.strip() == b"placed"
            assert len(spare.sessions) == 1
            with pytest.raises(SandboxCapabilityError, match="network-less"):
                async with Sandbox(
                    backend=RemoteBackend([RemoteEndpoint(strict.url, ALICE)])
                ) as sandbox:
                    await sandbox.create(policy=SandboxPolicy(network=NetworkAccess.ENABLED))
            with pytest.raises(SandboxCapabilityError, match="snapshots"):
                await RemoteBackend([RemoteEndpoint(strict.url, ALICE)]).prepare(
                    SandboxPolicy(workspace=True, required_capabilities=(Capability.SNAPSHOTS,)),
                    uuid.uuid4().hex,
                )

    asyncio.run(check())


def test_attach_tickets_are_single_use(tmp_path: Path) -> None:
    async def check() -> None:
        async with serving(tmp_path) as server:
            _, created = await call(server, "POST", "/v1/sessions", policy_body(), headers=key())
            execution = uuid.uuid4().hex
            base = f"/v1/sessions/{created['session']}/executions"
            body = {
                "execution": execution,
                "request": _wire.encode_request(request("print('ticket')")),
            }
            assert (await call(server, "POST", base, body))[0] == 200
            status, started = await call(server, "POST", f"{base}/{execution}/start")
            assert status == 200
            socket_url = "ws" + server.url.removeprefix("http") + "/v1/attach"
            headers = {_wire.TICKET_HEADER: started["ticket"]}
            frames: list[int] = []
            async with aiohttp.ClientSession() as http:
                async with http.ws_connect(socket_url, headers=headers) as socket:
                    frames.extend([message.data[0] async for message in socket])
                with pytest.raises(aiohttp.WSServerHandshakeError) as refused:
                    await http.ws_connect(socket_url, headers=headers)
                assert refused.value.status == 401
            assert frames[-1] == _wire.CHANNEL_EXIT
            status, code = await call(server, "GET", f"{base}/{execution}/exit")
            assert (status, code) == (200, {"exit_code": 0})
            status, report = await call(
                server,
                "POST",
                f"{base}/{execution}/terminate",
                {"policy": _wire.encode_termination_policy(QUICK)},
            )
            assert status == 200
            assert _wire.decode_report(report).resources_released

    asyncio.run(check())


def test_expired_lease_releases_the_session(tmp_path: Path) -> None:
    async def check() -> None:
        backend = ServedBackend()
        async with serving(tmp_path, backend, lease_seconds=3.0) as server:
            _, created = await call(server, "POST", "/v1/sessions", policy_body(), headers=key())
            [session] = backend.sessions.values()
            for _ in range(100):
                if session.closed:
                    break
                await asyncio.sleep(0.1)
            assert session.closed == 1
            status, _ = await call(server, "POST", f"/v1/sessions/{created['session']}/heartbeat")
            assert status == 404

    asyncio.run(check())


def test_restart_reconciles_sessions_a_previous_server_left_open(tmp_path: Path) -> None:
    async def check() -> None:
        journal_path = tmp_path / "journal.sqlite3"
        lost, failing = uuid.uuid4().hex, uuid.uuid4().hex
        journal = Journal(journal_path)
        await journal.open()
        await journal.begin_operation("alice", "x" * 16, "d", lost)
        await journal.set_session(lost, "open")
        await journal.begin_operation("alice", "y" * 16, _wire.digest(policy_body()), failing)
        await journal.close()

        class Partial(ServedBackend):
            @override
            async def reconcile(
                self, sandbox_id: str, policy: TerminationPolicy
            ) -> tuple[TerminationReport, ...]:
                if sandbox_id == failing:
                    self.reconciled.append(sandbox_id)
                    raise SandboxCapabilityError("cannot find it")
                return await super().reconcile(sandbox_id, policy)

        backend = Partial()
        server = RemoteServer(
            backend, TokenAuthenticator({ALICE: "alice"}), journal=journal_path, termination=QUICK
        )
        async with server:
            assert sorted(backend.reconciled) == sorted([lost, failing])
            assert set(server.unreconciled) == {failing}
            _, health = await call(server, "GET", "/v1/health")
            assert health["unreconciled"] == 1
            # The interrupted creation is replayed as a failure, never re-run.
            status, body = await call(
                server, "POST", "/v1/sessions", policy_body(), headers={"Idempotency-Key": "y" * 16}
            )
            assert (status, body["error"]["type"]) == (503, "backend")
            assert backend.sessions == {}
        journal = Journal(journal_path)
        await journal.open()
        try:
            remaining = {record.sandbox_id for record in await journal.unfinished_sessions()}
            assert remaining == {failing}
        finally:
            await journal.close()

    asyncio.run(check())


def test_lost_endpoint_reports_unavailable(tmp_path: Path) -> None:
    async def check() -> None:
        async with serving(tmp_path) as server:
            url = server.url
        report = await RemoteBackend([RemoteEndpoint(url, ALICE)], request_timeout=1.0).discover()
        assert not report.available
        assert report.error == "no remote endpoint is available"

    asyncio.run(check())


def _certificates(directory: Path) -> dict[str, str]:
    """Write a test CA, a 127.0.0.1 server certificate and a client certificate."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

    now = datetime.datetime.now(datetime.UTC)

    def issue(
        name: str,
        key: ec.EllipticCurvePrivateKey,
        issuer: x509.Name | None,
        signer: ec.EllipticCurvePrivateKey | None,
        *,
        ca: bool = False,
        usage: x509.ObjectIdentifier | None = None,
    ) -> x509.Certificate:
        subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
        builder = (
            x509.CertificateBuilder()
            .subject_name(subject)
            .issuer_name(issuer or subject)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(minutes=5))
            .not_valid_after(now + datetime.timedelta(hours=1))
            .add_extension(x509.BasicConstraints(ca=ca, path_length=None), critical=True)
            .add_extension(
                x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False
            )
            .add_extension(
                x509.AuthorityKeyIdentifier.from_issuer_public_key((signer or key).public_key()),
                critical=False,
            )
            .add_extension(
                x509.KeyUsage(
                    digital_signature=not ca,
                    content_commitment=False,
                    key_encipherment=False,
                    data_encipherment=False,
                    key_agreement=False,
                    key_cert_sign=ca,
                    crl_sign=ca,
                    encipher_only=False,
                    decipher_only=False,
                ),
                critical=True,
            )
        )
        if usage is ExtendedKeyUsageOID.SERVER_AUTH:
            builder = builder.add_extension(
                x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]),
                critical=False,
            )
        if usage is not None:
            builder = builder.add_extension(x509.ExtendedKeyUsage([usage]), critical=False)
        return builder.sign(signer or key, hashes.SHA256())

    def write(name: str, certificate: x509.Certificate, key: ec.EllipticCurvePrivateKey) -> None:
        (directory / f"{name}.pem").write_bytes(
            certificate.public_bytes(serialization.Encoding.PEM)
        )
        (directory / f"{name}.key").write_bytes(
            key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            )
        )

    ca_key = ec.generate_private_key(ec.SECP256R1())
    ca = issue("isolattice test CA", ca_key, None, None, ca=True)
    write("ca", ca, ca_key)
    for name, usage in (
        ("server", ExtendedKeyUsageOID.SERVER_AUTH),
        ("client", ExtendedKeyUsageOID.CLIENT_AUTH),
    ):
        key = ec.generate_private_key(ec.SECP256R1())
        write(name, issue(name, key, ca.subject, ca_key, usage=usage), key)
    return {
        name: str(directory / name)
        for name in ("ca.pem", "server.pem", "server.key", "client.pem", "client.key")
    }


def test_mutual_tls_carries_control_and_attach_traffic(tmp_path: Path) -> None:
    pytest.importorskip("cryptography", reason="certificate generation needs the signing extra")
    files = _certificates(tmp_path)
    context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH, cafile=files["ca.pem"])
    context.load_cert_chain(files["server.pem"], files["server.key"])
    context.verify_mode = ssl.CERT_REQUIRED

    async def check() -> None:
        async with serving(tmp_path, ssl_context=context) as server:
            assert server.url.startswith("https://127.0.0.1:")
            endpoint = RemoteEndpoint(
                server.url,
                ALICE,
                ca_file=files["ca.pem"],
                client_certificate=files["client.pem"],
                client_key=files["client.key"],
            )
            async with (
                Sandbox(backend=RemoteBackend([endpoint])) as sandbox,
                await sandbox.create(policy=SandboxPolicy(termination=QUICK)) as instance,
            ):
                result = await instance.run(
                    request("import sys; print(sys.stdin.read().upper())", stdin=b"tls")
                )
                assert (result.exit_code, result.stdout.strip()) == (0, b"TLS")
            # Without a client certificate the handshake itself is refused.
            anonymous = RemoteEndpoint(server.url, ALICE, ca_file=files["ca.pem"])
            report = await RemoteBackend([anonymous], request_timeout=5).discover()
            assert not report.available
            # A server certificate the client does not trust is refused too.
            untrusted = RemoteEndpoint(server.url, ALICE)
            assert not (await RemoteBackend([untrusted], request_timeout=5).discover()).available

    asyncio.run(check())


def statuses(*loads: tuple[int, float]) -> tuple[EndpointStatus, ...]:
    return tuple(
        EndpointStatus(RemoteEndpoint(f"http://127.0.0.1:{9000 + i}", ALICE), i, used, 4, latency)
        for i, (used, latency) in enumerate(loads)
    )


def test_builtin_placement_orders() -> None:
    a, b, c = statuses((1, 0.3), (0, 0.9), (3, 0.1))
    assert list(LeastLoadedPlacement().order((a, b, c))) == [b, a, c]
    assert list(LowestLatencyPlacement().order((a, b, c))) == [c, a, b]
    priority = PriorityPlacement({c.endpoint.url + "/": 5, a.endpoint.url: 1})
    assert list(priority.order((a, b, c))) == [c, a, b]
    rotation = RoundRobinPlacement()
    firsts = [rotation.order((a, b, c))[0] for _ in range(4)]
    assert firsts == [a, b, c, a]
    # An unhealthy endpoint is skipped and rotation resumes after the last first choice.
    assert rotation.order((a, c))[0] is c
    assert rotation.order((a, c))[0] is a
    assert list(rotation.order(())) == []
    with pytest.raises(TypeError, match="priorities"):
        PriorityPlacement({"http://127.0.0.1:1": 1.5})  # pyrefly: ignore[bad-assignment]


@given(
    st.lists(st.tuples(st.integers(0, 3), st.floats(0, 5, allow_nan=False)), min_size=0, max_size=6)
)
def test_builtin_placements_return_permutations(loads: list[tuple[int, float]]) -> None:
    candidates = statuses(*loads)
    for strategy in (
        LeastLoadedPlacement(),
        LowestLatencyPlacement(),
        PriorityPlacement({}),
        RoundRobinPlacement(),
    ):
        for _ in range(3):
            assert sorted(map(id, strategy.order(candidates))) == sorted(map(id, candidates))


class DroppingPlacement(PlacementStrategy):
    @override
    def order(self, candidates: Sequence[EndpointStatus]) -> Sequence[EndpointStatus]:
        return candidates[1:]


def test_placement_conformance_check() -> None:
    for strategy in (
        LeastLoadedPlacement(),
        LowestLatencyPlacement(),
        PriorityPlacement({"http://127.0.0.1:8002": 3}),
        RoundRobinPlacement(),
    ):
        check_placement_strategy(strategy)
    with pytest.raises(ConformanceError):
        check_placement_strategy(DroppingPlacement())
    with pytest.raises(TypeError):
        check_placement_strategy(object())


def test_strategies_choose_where_sessions_run(tmp_path: Path) -> None:
    async def place(remote: RemoteBackend) -> None:
        async with (
            Sandbox(backend=remote) as sandbox,
            await sandbox.create(policy=SandboxPolicy(termination=QUICK)) as instance,
        ):
            result = await instance.run(request("print('placed')"))
            assert result.stdout.strip() == b"placed"

    async def check() -> None:
        first, second = ServedBackend(), ServedBackend()
        async with serving(tmp_path, first) as one, serving(tmp_path, second) as two:
            endpoints = [RemoteEndpoint(one.url, ALICE), RemoteEndpoint(two.url, ALICE)]
            rotation = RemoteBackend(endpoints, placement=RoundRobinPlacement())
            for _ in range(4):
                await place(rotation)
            assert (len(first.sessions), len(second.sessions)) == (2, 2)
            preferred = RemoteBackend(
                endpoints, placement=PriorityPlacement({two.url: 10, one.url: 1})
            )
            for _ in range(2):
                await place(preferred)
            assert (len(first.sessions), len(second.sessions)) == (2, 4)
            await place(RemoteBackend(endpoints, placement=LowestLatencyPlacement()))
            assert len(first.sessions) + len(second.sessions) == 7
            with pytest.raises(SandboxBackendError, match="permutation"):
                await RemoteBackend(endpoints, placement=DroppingPlacement()).prepare(
                    SandboxPolicy(termination=QUICK), uuid.uuid4().hex
                )
            with pytest.raises(TypeError, match="PlacementStrategy"):
                RemoteBackend(endpoints, placement=object())  # pyrefly: ignore[bad-argument-type]

    asyncio.run(check())


# Checkpoint migration


class MigratingSession(WorkspaceSession):
    """Checkpoints, restores and reports usage; records the environments it checks."""

    def __init__(self, root: Path, environment: dict[str, str]) -> None:
        super().__init__(root)
        self.environment = environment
        self.checked: list[dict[str, str]] = []

    @override
    async def artifact_environment(self) -> Mapping[str, str]:
        return self.environment

    @override
    async def check_restore_environment(self, recorded: Mapping[str, str]) -> None:
        self.checked.append(dict(recorded))
        if recorded and recorded != self.environment:
            raise SandboxArtifactError("the checkpoint was taken on an incompatible engine")

    @override
    async def boundary_usage(self, boundary: Boundary) -> ResourceUsage:
        return ResourceUsage(memory_bytes=4096, cpu_seconds=0.5, processes=1)


class MigratingBackend(ServedBackend):
    def __init__(self, root: Path, environment: dict[str, str]) -> None:
        super().__init__()
        self.root = root
        self.environment = environment
        self.migrating: dict[str, MigratingSession] = {}

    @override
    async def prepare(self, policy: SandboxPolicy, sandbox_id: str) -> ClosingSession:
        session = MigratingSession(self.root, self.environment)
        self.migrating[sandbox_id] = session
        return session  # pyrefly: ignore[bad-return]


def test_checkpoint_moves_a_workload_between_remote_servers(tmp_path: Path) -> None:
    artifacts = tmp_path / "store"
    artifacts.mkdir()
    staging = tmp_path / "staging"
    staging.mkdir()
    engine = {"engine": "test-1"}

    async def check() -> None:
        first = MigratingBackend(tmp_path, engine)
        second = MigratingBackend(tmp_path, engine)
        async with serving(tmp_path, first) as source, serving(tmp_path, second) as target:
            for backend, server in ((first, source), (second, target)):
                remote = RemoteBackend([RemoteEndpoint(server.url, ALICE)])
                report = await remote.discover()
                assert report.capabilities[Capability.SNAPSHOTS].state is (
                    CapabilityState.UNSUPPORTED
                )
                del backend
            store = LocalArtifactStore(artifacts)
            async with (
                Sandbox(
                    backend=RemoteBackend([RemoteEndpoint(source.url, ALICE)]),
                    artifact_store=store,
                    staging_directory=staging,
                ) as sandbox,
                await sandbox.create(policy=SandboxPolicy(termination=QUICK)) as instance,
            ):
                handle = await instance.start(request("import time; time.sleep(30)"))
                [origin] = first.migrating.values()
                await origin.started.wait()
                await handle.started()
                usage = await handle.usage()
                assert usage.memory_bytes == 4096
                manifest = await handle.checkpoint("moved", leave_running=False)
                assert origin.leave_running == [False]
                assert dict(manifest.metadata) == engine
                report = await handle.cancel()
                assert report is not None
                assert report.resources_released
            async with (
                Sandbox(
                    backend=RemoteBackend([RemoteEndpoint(target.url, ALICE)]),
                    artifact_store=store,
                    staging_directory=staging,
                ) as sandbox,
                await sandbox.create(policy=SandboxPolicy(termination=QUICK)) as instance,
            ):
                restored = await instance.restore("moved", keep_connections=True)
                [destination] = second.migrating.values()
                await destination.restored_event.wait()
                assert destination.kept_connections == [True]
                assert destination.checked == [engine]
                assert destination.restored[0].startswith(b"checkpoint:")
                await destination.started.wait()
                await restored.cancel(force=True)
            assert list(staging.iterdir()) == []

    asyncio.run(check())


def test_incompatible_checkpoint_environment_is_refused_remotely(tmp_path: Path) -> None:
    store = LocalArtifactStore(tmp_path / "store")
    (tmp_path / "store").mkdir()

    async def check() -> None:
        first = MigratingBackend(tmp_path, {"engine": "old"})
        second = MigratingBackend(tmp_path, {"engine": "new"})
        async with serving(tmp_path, first) as source, serving(tmp_path, second) as target:
            async with (
                Sandbox(
                    backend=RemoteBackend([RemoteEndpoint(source.url, ALICE)]),
                    artifact_store=store,
                ) as sandbox,
                await sandbox.create(policy=SandboxPolicy(termination=QUICK)) as instance,
            ):
                handle = await instance.start(request("import time; time.sleep(30)"))
                [origin] = first.migrating.values()
                await origin.started.wait()
                await handle.started()
                await handle.checkpoint("old")
                await handle.cancel(force=True)
            async with (
                Sandbox(
                    backend=RemoteBackend([RemoteEndpoint(target.url, ALICE)]),
                    artifact_store=store,
                ) as sandbox,
                await sandbox.create(policy=SandboxPolicy(termination=QUICK)) as instance,
            ):
                with pytest.raises(SandboxArtifactError, match="incompatible engine"):
                    await instance.restore("old")
                [destination] = second.migrating.values()
                assert destination.restored == []

    asyncio.run(check())


def test_restore_upload_is_verified_and_bounded(tmp_path: Path) -> None:
    async def check() -> None:
        backend = MigratingBackend(tmp_path, {})
        async with serving(tmp_path, backend) as server:
            status, created = await call(
                server, "POST", "/v1/sessions", policy_body(), headers=key()
            )
            assert status == 200
            path = f"/v1/sessions/{created['session']}/restores/{uuid.uuid4().hex}"
            payload = b"checkpoint:archive"
            good = hashlib.sha256(payload).hexdigest()
            auth = {"Authorization": f"Bearer {ALICE}"}
            async with aiohttp.ClientSession() as http:
                for headers, data, expected in (
                    ({_wire.DIGEST_HEADER: "0" * 64}, payload, "does not match its digest"),
                    ({_wire.DIGEST_HEADER: "nope"}, payload, "SHA-256"),
                    ({_wire.DIGEST_HEADER: good}, b"", "Content-Length"),
                ):
                    async with http.post(
                        server.url + path, data=data, headers={**auth, **headers}
                    ) as response:
                        assert response.status == 400
                        assert expected in (await response.json())["error"]["message"]
                for query in (
                    "?keep_connections=false",
                    "?keep_connections=1",
                    "?keep_connections=true&keep_connections=true",
                    "?other=true",
                ):
                    async with http.post(
                        server.url + path + query,
                        data=payload,
                        headers={**auth, _wire.DIGEST_HEADER: good},
                    ) as response:
                        assert response.status == 400
                        assert "keep_connections" in (await response.json())["error"]["message"]
                async with http.post(
                    server.url + path, data=payload, headers={**auth, _wire.DIGEST_HEADER: good}
                ) as response:
                    assert response.status == 200
                [session] = backend.migrating.values()
                assert session.restored == [payload]
                assert session.kept_connections == [False]
                # The same execution ID cannot be reused for another archive or mode.
                async with http.post(
                    server.url + path + "?keep_connections=true",
                    data=payload,
                    headers={**auth, _wire.DIGEST_HEADER: good},
                ) as response:
                    assert response.status == 409
                # The same execution ID cannot be reused for another archive.
                other = hashlib.sha256(b"other").hexdigest()
                async with http.post(
                    server.url + path, data=b"other", headers={**auth, _wire.DIGEST_HEADER: other}
                ) as response:
                    assert response.status == 409
            await call(server, "DELETE", f"/v1/sessions/{created['session']}")
            assert session.closed == 1

    asyncio.run(check())


def test_usage_and_checkpoint_codecs() -> None:
    usage = ResourceUsage(memory_bytes=1, memory_peak_bytes=2, cpu_seconds=0.5, processes=3)
    assert _wire.decode_usage(_wire.encode_usage(usage)) == usage
    with pytest.raises(_wire.WireError):
        _wire.decode_usage({**_wire.encode_usage(usage), "extra": 1})
    with pytest.raises(_wire.WireError):
        _wire.decode_usage({**_wire.encode_usage(usage), "processes": -1})
    with pytest.raises(_wire.WireError, match="too many"):
        _wire.decode_environment({f"k{index}": "v" for index in range(33)})
    with pytest.raises(_wire.WireError):
        _wire.decode_environment(["engine"])


# Disconnects


async def eventually(condition: Callable[[], bool]) -> None:
    async with asyncio.timeout(10):
        while not condition():  # noqa: ASYNC110 - polls test-owned state without an event
            await asyncio.sleep(0.01)


def test_lost_attach_connection_fails_and_still_terminates(tmp_path: Path) -> None:
    async def check() -> None:
        backend = ServedBackend()
        async with serving(tmp_path, backend) as server:
            remote = RemoteBackend([RemoteEndpoint(server.url, ALICE)])
            async with (
                Sandbox(backend=remote) as sandbox,
                await sandbox.create(policy=SandboxPolicy(termination=QUICK)) as instance,
            ):
                handle = await instance.start(request("import time; time.sleep(60)"))
                await handle.started()
                [served] = server._sessions.values()
                [execution] = served.executions.values()
                await eventually(lambda: execution.attached is not None)
                assert execution.attached is not None
                await execution.attached.close()
                with pytest.raises(SandboxBackendError, match="attach connection was lost"):
                    await handle.wait()
            [session] = backend.sessions.values()
            assert session.terminations == 1
            assert all(process.returncode is not None for process in session.processes.values())

    asyncio.run(check())


def test_lost_server_never_reports_successful_termination(tmp_path: Path) -> None:
    async def check() -> None:
        backend = ServedBackend()
        async with serving(tmp_path, backend) as server:
            remote = RemoteBackend([RemoteEndpoint(server.url, ALICE)], request_timeout=2.0)
            policy = SandboxPolicy(
                termination=TerminationPolicy(graceful_timeout=0.5, cleanup_deadline=2.0)
            )
            sandbox = Sandbox(backend=remote)
            instance = await sandbox.create(policy=policy)
            handle = await instance.start(request("import time; time.sleep(60)"))
            await handle.started()
            # The server releases its sessions; the client can no longer verify.
            await server.close()
            with pytest.raises(TerminationVerificationError) as failure:
                await handle.cancel()
            report = failure.value.report
            assert report is not None
            assert report.state == "unknown"
            assert not report.resources_released
            # Late cleanup is bounded by the cleanup deadline; waiting makes close() deterministic.
            await eventually(lambda: not instance.pending_late_cleanups)
            with pytest.raises(BaseExceptionGroup) as stopped:
                await instance.close()
            assert stopped.group_contains(TerminationVerificationError, match="unknown")
            # The session stays on the server for the operator to reconcile.
            assert stopped.group_contains(SandboxBackendError, match="could not be reached")
            with pytest.raises(BaseExceptionGroup):
                await sandbox.close()
            [session] = backend.sessions.values()
            assert session.terminations == 1

    asyncio.run(check())
