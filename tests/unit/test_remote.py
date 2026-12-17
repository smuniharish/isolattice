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
import json
import os
import sqlite3
import ssl
import stat
import subprocess
import sys
import threading
import uuid
from pathlib import Path
from typing import TYPE_CHECKING, Any, override

import aiohttp
from aiohttp.test_utils import make_mocked_request
from hypothesis import given
from hypothesis import strategies as st

from isolattice import (
    BackendPreparationError,
    BackendReport,
    CancellationRequest,
    Capability,
    CapabilityEvidence,
    CapabilityState,
    CheckpointRequest,
    CheckpointRestoreRequest,
    EgressRule,
    ExecutionRequest,
    LocalArtifactStore,
    LocalArtifactStoreConfiguration,
    NetworkAccess,
    QuotaConfiguration,
    QuotaResourceController,
    QuotaUsageRequest,
    ResourceBudget,
    ResourceUsage,
    RestoreEnvironmentRequest,
    Sandbox,
    SandboxArtifactError,
    SandboxBackendError,
    SandboxCapabilityError,
    SandboxConfiguration,
    SandboxCreateRequest,
    SandboxPolicy,
    SandboxStateError,
    SandboxTimeoutError,
    TerminationPolicy,
    TerminationReport,
    TerminationVerificationError,
)
from isolattice import _artifacts as artifact_module
from isolattice.backend import (
    Backend,
    Boundary,
    BoundaryCheckpointRequest,
    BoundaryTerminationRequest,
    PreparationRequest,
    ReconciliationRequest,
    RecoverableReconciliationRequest,
    RecoveryBoundary,
    RecoveryResource,
    RecoveryState,
)
from isolattice.remote import (
    AuthenticationRequest,
    Authenticator,
    EndpointStatus,
    LeastLoadedPlacement,
    LowestLatencyPlacement,
    PlacementRequest,
    PlacementStrategy,
    PriorityPlacement,
    PriorityPlacementConfiguration,
    RemoteAdmission,
    RemoteAdmissionRequest,
    RemoteBackend,
    RemoteBackendConfiguration,
    RemoteEndpoint,
    RemoteServer,
    RemoteServerConfiguration,
    RoundRobinPlacement,
    TokenAuthenticator,
    TokenAuthenticatorConfiguration,
    UnreconciledSession,
    UnreconciledSessionResolution,
    UnreconciledSessionsRequest,
    _wire,
    resolve_unreconciled_session,
    unreconciled_sessions,
)
from isolattice.remote import server as server_module
from isolattice.remote._journal import Journal
from isolattice.remote.client import _Api, _RemoteSession, _TransportError
from isolattice.testing import (
    AuthenticatorCheck,
    ConformanceError,
    PlacementStrategyCheck,
    check_authenticator,
    check_placement_strategy,
)
from tests.unit.test_async_runtime import FakeSession, exceptions, request
from tests.unit.test_runtime_artifacts import WorkspaceSession

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Callable, Mapping, Sequence

    from isolattice.remote._journal import OperationState, SessionState

ALICE = "a" * 40
# Bounds only a hang; events are expected far sooner, even on loaded CI runners.
_HANG_GUARD = 60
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
    async def prepare(self, preparation: PreparationRequest, /) -> ClosingSession:
        sandbox_id = preparation.sandbox_id
        session = ClosingSession()
        self.sessions[sandbox_id] = session
        return session

    @override
    async def reconcile(
        self, reconciliation: ReconciliationRequest, /
    ) -> tuple[TerminationReport, ...]:
        sandbox_id = reconciliation.sandbox_id
        self.reconciled.append(sandbox_id)
        if self.reconcile_error is not None:
            raise self.reconcile_error
        return ()

    @override
    async def reconcile_recoverable(
        self, reconciliation: RecoverableReconciliationRequest, /
    ) -> tuple[TerminationReport, ...]:
        sandbox_id = reconciliation.sandbox_id
        policy = reconciliation.policy
        return await self.reconcile(ReconciliationRequest(sandbox_id, policy))


async def journal_session(
    journal: Journal, backend: type[Backend], key: str, digest: str, sandbox_id: str
) -> None:
    """Journal a session as the server does before it first contacts ``backend``."""
    await journal.begin_operation("alice", key, digest, sandbox_id)
    await journal.begin_recovery(
        sandbox_id, f"{backend.__module__}:{backend.__qualname__}", "ab" * 32
    )


class DenyNetwork(RemoteAdmission):
    @override
    async def admit(self, request: RemoteAdmissionRequest, /) -> None:
        if request.policy.network is not NetworkAccess.NONE:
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
        RemoteServerConfiguration(
            backend if backend is not None else ServedBackend(),
            authenticator
            if authenticator is not None
            else TokenAuthenticator(TokenAuthenticatorConfiguration({ALICE: "alice", BOB: "bob"})),
            journal=tmp_path / f"journal-{uuid.uuid4().hex}.sqlite3",
            termination=QUICK,
            **options,
        )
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
    authenticator = TokenAuthenticator(
        TokenAuthenticatorConfiguration({ALICE: "alice", BOB: "bob"})
    )
    assert asyncio.run(authenticator.authenticate(AuthenticationRequest(ALICE))) == "alice"
    assert asyncio.run(authenticator.authenticate(AuthenticationRequest(BOB))) == "bob"
    assert asyncio.run(authenticator.authenticate(AuthenticationRequest("c" * 40))) is None
    with pytest.raises(ValueError, match="32 characters"):
        TokenAuthenticator(TokenAuthenticatorConfiguration({"short": "alice"}))
    with pytest.raises(ValueError, match="at least one"):
        TokenAuthenticator(TokenAuthenticatorConfiguration({}))
    with pytest.raises(ValueError, match="owners"):
        TokenAuthenticator(TokenAuthenticatorConfiguration({ALICE: ""}))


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


def test_journal_rejects_updates_without_an_ownership_record(tmp_path: Path) -> None:
    async def check() -> None:
        journal = Journal(tmp_path / "missing-record.sqlite3")
        await journal.open()
        try:
            with pytest.raises(SandboxBackendError, match=r"session.*record"):
                await journal.set_session(uuid.uuid4().hex, "closed")
            with pytest.raises(SandboxBackendError, match=r"operation.*record"):
                await journal.finish_operation("alice", "missing", "completed", {})
        finally:
            await journal.close()

    asyncio.run(check())


def test_journal_persists_recovery_evidence_across_reopening(tmp_path: Path) -> None:
    async def check() -> None:
        path = tmp_path / "recovery.sqlite3"
        session_id = uuid.uuid4().hex
        execution_id = uuid.uuid4().hex
        journal = Journal(path)
        await journal.open()
        await journal.begin_operation("alice", "key", "digest", session_id)
        await journal.begin_recovery(session_id, "backend:example", "ab" * 32)
        await journal.record_resource(session_id, RecoveryResource("namespace", "ns", "ns-id"))
        await journal.recovery_ready(session_id)
        await journal.begin_boundary(session_id, execution_id)
        await journal.record_resource(
            session_id, RecoveryResource("policy", "policy-name", "policy-id", "boundary-id")
        )
        await journal.record_boundary(session_id, execution_id, "pod", "pod-name", "boundary-id")
        await journal.close()

        reopened = Journal(path)
        await reopened.open()
        try:
            evidence = await reopened.recovery(session_id)
            assert evidence is not None
            assert evidence.backend == "backend:example"
            assert evidence.ready
            assert set(evidence.resources) == {
                RecoveryResource("namespace", "ns", "ns-id"),
                RecoveryResource("policy", "policy-name", "policy-id", "boundary-id"),
            }
            assert evidence.boundaries == (
                RecoveryBoundary(execution_id, "pod", "pod-name", "boundary-id"),
            )
            await reopened.set_session(session_id, "closed")
            with pytest.raises(SandboxBackendError, match="released"):
                await reopened.record_resource(session_id, RecoveryResource("late", "late"))
        finally:
            await reopened.close()

    asyncio.run(check())


def test_journal_admission_is_atomic_when_session_insert_fails(tmp_path: Path) -> None:
    async def check() -> None:
        journal = Journal(tmp_path / "journal-atomic.sqlite3")
        await journal.open()
        try:
            session = uuid.uuid4().hex
            await journal.begin_operation("alice", "first", "d", session)
            with pytest.raises(sqlite3.IntegrityError):
                await journal.begin_operation("alice", "second", "d", session)
            assert await journal.operation("alice", "second") is None
            record = await journal.session(session)
            assert record is not None
            assert record.owner == "alice"
        finally:
            await journal.close()

    asyncio.run(check())


def test_journal_refuses_a_second_server_before_reconciliation(tmp_path: Path) -> None:
    async def check() -> None:
        path = tmp_path / "journal-concurrent.sqlite3"
        first = Journal(path)
        await first.open()
        sandbox_id = uuid.uuid4().hex
        await journal_session(first, ServedBackend, "key", "digest", sandbox_id)
        backend = ServedBackend()
        second = RemoteServer(
            RemoteServerConfiguration(
                backend,
                TokenAuthenticator(TokenAuthenticatorConfiguration({ALICE: "alice"})),
                journal=path,
            )
        )
        try:
            with pytest.raises(SandboxBackendError, match=r"journal.*owned"):
                await second.start()
            assert backend.reconciled == []
            record = await first.session(sandbox_id)
            assert record is not None
            assert record.state == "preparing"
        finally:
            await second.close()
            await first.close()
        await second.start()
        try:
            assert backend.reconciled == [sandbox_id]
        finally:
            await second.close()

    asyncio.run(check())


_JOURNAL_PROCESS = """
import asyncio
import json
import sys
from pathlib import Path

sys.path[:0] = json.loads(sys.argv[3])
from isolattice.remote._journal import Journal

async def main():
    journal = Journal(Path(sys.argv[1]))
    await asyncio.to_thread(sys.stdin.readline)
    try:
        await journal.open()
    except Exception as error:
        print(f"failed:{type(error).__name__}", flush=True)
        return
    await journal.begin_operation("alice", sys.argv[2], "digest", sys.argv[2])
    if sys.argv[4] in ("intent", "confirmed"):
        from isolattice.backend import RecoveryResource
        await journal.begin_recovery(sys.argv[2], sys.argv[5], "ab" * 32)
        await journal.record_resource(sys.argv[2], RecoveryResource("pvc-intent", "claim"))
        if sys.argv[4] == "confirmed":
            await journal.record_resource(sys.argv[2], RecoveryResource("pvc", "claim", "uid"))
        print("recorded", flush=True)
        sys.stdin.readline()
        return
    if sys.argv[4] != "normal":
        await journal.set_session(sys.argv[2], "open")
        if sys.argv[4] in ("resource", "boundary"):
            await journal.begin_recovery(sys.argv[2], "backend:example", "ab" * 32)
        if sys.argv[4] == "boundary":
            await journal.recovery_ready(sys.argv[2])
            await journal.begin_boundary(sys.argv[2], "e" * 32)
        def transition(connection):
            connection.execute("BEGIN IMMEDIATE")
            if sys.argv[4] == "resource":
                connection.execute(
                    "INSERT INTO recovery_resources VALUES (?, 'pvc', 'claim', 'uid', NULL)",
                    (sys.argv[2],),
                )
            elif sys.argv[4] == "boundary":
                connection.execute(
                    "UPDATE recovery_boundaries SET kind = 'pod', name = 'pod', "
                    "identifier = 'uid' WHERE session = ?", (sys.argv[2],),
                )
            else:
                connection.execute(
                    "UPDATE sessions SET state = ? WHERE id = ?", (sys.argv[4], sys.argv[2])
                )
            print("transaction-open", flush=True)
            sys.stdin.readline()
            connection.execute("COMMIT")
        await journal._run(transition)
        await journal.close()
        return
    print("acquired", flush=True)
    await asyncio.to_thread(sys.stdin.readline)
    await journal.close()

asyncio.run(main())
"""


async def _journal_process(
    path: Path, sandbox_id: str, mode: str = "normal", backend: str = ""
) -> asyncio.subprocess.Process:
    executable = (
        str(Path(sys.base_prefix) / "python.exe") if sys.platform == "win32" else sys.executable
    )
    return await asyncio.create_subprocess_exec(
        executable,
        "-c",
        _JOURNAL_PROCESS,
        str(path),
        sandbox_id,
        json.dumps(sys.path),
        mode,
        backend,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )


async def _process_command(process: asyncio.subprocess.Process, command: bytes) -> None:
    assert process.stdin is not None
    process.stdin.write(command + b"\n")
    await process.stdin.drain()


async def _process_line(process: asyncio.subprocess.Process) -> bytes:
    assert process.stdout is not None
    return (await asyncio.wait_for(process.stdout.readline(), _HANG_GUARD)).rstrip(b"\r\n")


async def _reap_journal_process(process: asyncio.subprocess.Process) -> None:
    if process.returncode is None:
        process.kill()
    if process.stdin is not None:
        process.stdin.close()
        with contextlib.suppress(BrokenPipeError, ConnectionResetError):
            await process.stdin.wait_closed()
    await asyncio.wait_for(process.communicate(), _HANG_GUARD)


async def _open_after_killed_owner(journal: Journal) -> None:
    # Windows unlocks a killed process's byte-range locks asynchronously after it exits.
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _HANG_GUARD
    while True:
        try:
            await journal.open()
        except SandboxBackendError as error:
            if sys.platform != "win32" or "already be owned" not in str(error):
                raise
            if loop.time() >= deadline:
                raise
            await asyncio.sleep(0.05)
        else:
            return


async def _assert_journal_owned_by_another_process(path: Path) -> None:
    contender = await _journal_process(path, uuid.uuid4().hex)
    try:
        await _process_command(contender, b"start")
        assert await _process_line(contender) == b"failed:SandboxBackendError"
        assert await asyncio.wait_for(contender.wait(), _HANG_GUARD) == 0
    finally:
        await _reap_journal_process(contender)


@pytest.mark.parametrize("crash", [False, True])
def test_journal_exclusive_ownership_survives_until_process_exit(
    tmp_path: Path, crash: bool
) -> None:
    async def check() -> None:
        path = tmp_path / "process-owned.sqlite3"
        sandbox_id = uuid.uuid4().hex
        owner = await _journal_process(path, sandbox_id)
        contender = Journal(path)
        try:
            await _process_command(owner, b"start")
            assert await _process_line(owner) == b"acquired"
            with pytest.raises(SandboxBackendError, match=r"journal.*owned"):
                await contender.open()
            if crash:
                owner.kill()
            else:
                await _process_command(owner, b"close")
            returncode = await asyncio.wait_for(owner.wait(), _HANG_GUARD)
            assert (returncode != 0) if crash else (returncode == 0)
            await (_open_after_killed_owner(contender) if crash else contender.open())
            record = await contender.session(sandbox_id)
            assert record is not None
            assert record.state == "preparing"
        finally:
            await _reap_journal_process(owner)
            await contender.close()

    asyncio.run(check())


def test_simultaneous_journal_processes_have_exactly_one_owner(tmp_path: Path) -> None:
    async def check() -> None:
        path = tmp_path / "process-race.sqlite3"
        sandbox_ids = [uuid.uuid4().hex, uuid.uuid4().hex]
        processes = [await _journal_process(path, sandbox_id) for sandbox_id in sandbox_ids]
        try:
            await asyncio.gather(*(_process_command(process, b"start") for process in processes))
            results = await asyncio.gather(*(_process_line(process) for process in processes))
            assert sorted(results) == [b"acquired", b"failed:SandboxBackendError"]
            winner = results.index(b"acquired")
            await _process_command(processes[winner], b"close")
            assert await asyncio.wait_for(processes[winner].wait(), _HANG_GUARD) == 0
            assert await asyncio.wait_for(processes[1 - winner].wait(), _HANG_GUARD) == 0
            journal = Journal(path)
            await journal.open()
            try:
                records = await journal.unfinished_sessions()
                assert [record.sandbox_id for record in records] == [sandbox_ids[winner]]
            finally:
                await journal.close()
        finally:
            for process in processes:
                await _reap_journal_process(process)

    asyncio.run(check())


@pytest.mark.parametrize("uncommitted_state", ["closing", "cleanup_pending", "released", "closed"])
def test_journal_crash_rolls_back_uncommitted_session_transition(
    tmp_path: Path, uncommitted_state: str
) -> None:
    async def check() -> None:
        path = tmp_path / "crashed-transition.sqlite3"
        sandbox_id = uuid.uuid4().hex
        owner = await _journal_process(path, sandbox_id, uncommitted_state)
        journal = Journal(path)
        try:
            await _process_command(owner, b"start")
            assert await _process_line(owner) == b"transaction-open"
            owner.kill()
            assert await asyncio.wait_for(owner.wait(), _HANG_GUARD) != 0
            await _open_after_killed_owner(journal)
            record = await journal.session(sandbox_id)
            assert record is not None
            assert record.state == "open"
        finally:
            await _reap_journal_process(owner)
            await journal.close()

    asyncio.run(check())


@pytest.mark.parametrize("stage", ["resource", "boundary"])
def test_journal_crash_does_not_commit_partial_allocation_evidence(
    tmp_path: Path, stage: str
) -> None:
    async def check() -> None:
        path = tmp_path / "crashed-allocation.sqlite3"
        sandbox_id = uuid.uuid4().hex
        owner = await _journal_process(path, sandbox_id, stage)
        journal = Journal(path)
        try:
            await _process_command(owner, b"start")
            assert await _process_line(owner) == b"transaction-open"
            owner.kill()
            assert await asyncio.wait_for(owner.wait(), _HANG_GUARD) != 0
            await _open_after_killed_owner(journal)
            recovery = await journal.recovery(sandbox_id)
            assert recovery is not None
            assert not recovery.resources
            if stage == "resource":
                assert not recovery.ready
                assert not recovery.boundaries
            else:
                assert recovery.ready
                assert recovery.boundaries == (RecoveryBoundary("e" * 32),)
        finally:
            await _reap_journal_process(owner)
            await journal.close()

    asyncio.run(check())


def _foreign_journal(path: Path, *statements: str) -> None:
    """Write a journal that this release did not create."""
    os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
    connection = sqlite3.connect(path)
    try:
        with connection:
            for statement in statements:
                connection.execute(statement)
    finally:
        connection.close()


def _schema_state(path: Path) -> tuple[int, set[str]]:
    connection = sqlite3.connect(path)
    try:
        version = connection.execute("PRAGMA user_version").fetchone()[0]
        tables = {
            row[0]
            for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
    finally:
        connection.close()
    return version, tables


def test_fresh_journal_uses_the_current_schema(tmp_path: Path) -> None:
    async def check() -> None:
        path = tmp_path / "fresh.sqlite3"
        journal = Journal(path)
        await journal.open()
        await journal.close()
        assert _schema_state(path) == (
            1,
            {
                "operations",
                "sessions",
                "recovery_sessions",
                "recovery_resources",
                "recovery_boundaries",
                "resolutions",
            },
        )
        reopened = Journal(path)
        await reopened.open()
        await reopened.close()
        assert _schema_state(path)[0] == 1

    asyncio.run(check())


@pytest.mark.parametrize(
    "statements",
    [
        ("CREATE TABLE sessions (id TEXT PRIMARY KEY)",),
        ("CREATE TABLE sessions (id TEXT PRIMARY KEY)", "PRAGMA user_version = 2"),
        ("PRAGMA user_version = 2",),
    ],
    ids=["unversioned", "newer", "newer-empty"],
)
def test_journal_refuses_other_schemas_without_modifying_them(
    tmp_path: Path, statements: tuple[str, ...]
) -> None:
    async def check() -> None:
        path = tmp_path / "foreign.sqlite3"
        _foreign_journal(path, *statements)
        before = _schema_state(path)
        for _ in range(2):
            # The second attempt proves that the refused open released ownership.
            with pytest.raises(SandboxBackendError, match="unsupported schema"):
                await Journal(path).open()
        assert _schema_state(path) == before

    asyncio.run(check())


def test_journal_resolution_requires_evidence_and_keeps_an_audit_record(tmp_path: Path) -> None:
    async def check() -> None:
        path = tmp_path / "resolution.sqlite3"
        journal = Journal(path)
        await journal.open()
        try:
            lost = uuid.uuid4().hex
            await journal.begin_operation("alice", "lost", "digest", lost)
            await journal.set_session(lost, "unreconciled", "lost")
            current = uuid.uuid4().hex
            await journal.begin_operation("alice", "key", "digest", current)
            for evidence in ("", "   ", "x" * 1025, "line\nbreak"):
                with pytest.raises(ValueError, match="evidence"):
                    await journal.resolve(lost, evidence)
            with pytest.raises(SandboxBackendError, match="only unreconciled"):
                await journal.resolve(current, "inventory checked")
            with pytest.raises(SandboxBackendError, match="missing"):
                await journal.resolve(uuid.uuid4().hex, "inventory checked")
            await journal.resolve(lost, "podman ps -a --filter label=... was empty")
            record = await journal.session(lost)
            assert record is not None
            assert (record.state, record.detail) == ("closed", "operator resolved")
            with pytest.raises(SandboxBackendError, match="only unreconciled"):
                await journal.resolve(lost, "again")
            await journal.prune(float("inf"))
            assert await journal.session(lost) is None
        finally:
            await journal.close()
        connection = sqlite3.connect(path)
        try:
            audit = connection.execute(
                "SELECT session, owner, previous_state, previous_detail, evidence FROM resolutions"
            ).fetchall()
        finally:
            connection.close()
        assert audit == [
            (lost, "alice", "unreconciled", "lost", "podman ps -a --filter label=... was empty")
        ]

    asyncio.run(check())


async def _exit_retaining_server(server: RemoteServer, path: Path) -> None:
    """Release the listener and journal as process exit does after an incomplete shutdown."""
    with pytest.raises(SandboxBackendError, match=r"journal.*owned"):
        await unreconciled_sessions(UnreconciledSessionsRequest(path))
    if server._runner is not None:
        await server._runner.cleanup()
    await server._journal.close()


def test_operator_resolves_unreconciled_sessions_only_while_the_server_is_stopped(
    tmp_path: Path,
) -> None:
    async def check() -> None:
        path = tmp_path / "operator.sqlite3"
        journal = Journal(path)
        await journal.open()
        sandbox_id = uuid.uuid4().hex
        try:
            await journal_session(journal, ServedBackend, "k" * 16, "d", sandbox_id)
            await journal.set_session(sandbox_id, "open")
        finally:
            await journal.close()
        backend = ServedBackend()
        backend.reconcile_error = SandboxBackendError("sensitive engine detail")
        server = RemoteServer(
            RemoteServerConfiguration(
                backend,
                TokenAuthenticator(TokenAuthenticatorConfiguration({ALICE: "alice"})),
                journal=path,
            )
        )
        await server.start()
        try:
            with pytest.raises(SandboxBackendError, match=r"journal.*owned"):
                await resolve_unreconciled_session(
                    UnreconciledSessionResolution(path, sandbox_id, evidence="checked")
                )
        finally:
            with pytest.raises(TerminationVerificationError, match="remain unreconciled"):
                await server.close()
            await _exit_retaining_server(server, path)
        assert await unreconciled_sessions(UnreconciledSessionsRequest(path)) == (
            UnreconciledSession(sandbox_id, "alice", "reconciliation failed: SandboxBackendError"),
        )
        with pytest.raises(TypeError, match="evidence"):
            UnreconciledSessionResolution(path, sandbox_id, evidence=None)  # pyrefly: ignore[bad-argument-type]
        with pytest.raises(TypeError, match="resolution must be"):
            await resolve_unreconciled_session(path)  # pyrefly: ignore[bad-argument-type]
        with pytest.raises(TypeError, match="sandbox_id"):
            await resolve_unreconciled_session(
                UnreconciledSessionResolution(path, "", evidence="checked")
            )
        await resolve_unreconciled_session(
            UnreconciledSessionResolution(
                path, sandbox_id, evidence="podman ps -a --filter label=... was empty"
            )
        )
        assert await unreconciled_sessions(UnreconciledSessionsRequest(path)) == ()

    asyncio.run(check())


@pytest.mark.parametrize("ready", [False, True])
def test_restart_reconciles_current_sessions_from_their_evidence(
    tmp_path: Path, ready: bool
) -> None:
    class RecordingBackend(ServedBackend):
        def __init__(self) -> None:
            super().__init__()
            self.evidence: list[RecoveryState | None] = []

        @override
        async def reconcile_recoverable(
            self, reconciliation: RecoverableReconciliationRequest, /
        ) -> tuple[TerminationReport, ...]:
            sandbox_id = reconciliation.sandbox_id
            policy = reconciliation.policy
            recovery = reconciliation.recovery
            self.evidence.append(recovery)
            return await self.reconcile(ReconciliationRequest(sandbox_id, policy))

    async def check() -> None:
        path = tmp_path / "current.sqlite3"
        journal = Journal(path)
        await journal.open()
        unallocated, allocated = uuid.uuid4().hex, uuid.uuid4().hex
        try:
            await journal.begin_operation("alice", "first", "digest", unallocated)
            await journal_session(journal, RecordingBackend, "second", "digest", allocated)
            await journal.record_resource(allocated, RecoveryResource("pvc-intent", "claim"))
            await journal.record_resource(allocated, RecoveryResource("pvc", "claim", "uid"))
            if ready:
                await journal.recovery_ready(allocated)
        finally:
            await journal.close()
        backend = RecordingBackend()
        for _ in range(2):
            server = RemoteServer(
                RemoteServerConfiguration(
                    backend,
                    TokenAuthenticator(TokenAuthenticatorConfiguration({ALICE: "alice"})),
                    journal=path,
                )
            )
            await server.start()
            await server.close()
        # The unallocated session closes without contacting the backend.
        assert backend.reconciled == [allocated]
        [evidence] = backend.evidence
        assert evidence is not None
        assert evidence.ready is ready
        assert set(evidence.resources) == {
            RecoveryResource("pvc-intent", "claim"),
            RecoveryResource("pvc", "claim", "uid"),
        }
        journal = Journal(path)
        await journal.open()
        try:
            assert await journal.unfinished_sessions() == ()
            record = await journal.session(unallocated)
            assert record is not None
            assert record.detail == "preparation stopped before backend allocation"
        finally:
            await journal.close()

    asyncio.run(check())


@pytest.mark.parametrize("stage", ["intent", "confirmed"])
def test_process_death_during_preparation_recovers_only_durable_allocation_evidence(
    tmp_path: Path, stage: str
) -> None:
    class UncertainBackend(ServedBackend):
        """Refuses unconfirmed intents, as the built-in backends do."""

        def __init__(self) -> None:
            super().__init__()
            self.evidence: list[RecoveryState | None] = []

        @override
        async def reconcile_recoverable(
            self, reconciliation: RecoverableReconciliationRequest, /
        ) -> tuple[TerminationReport, ...]:
            sandbox_id = reconciliation.sandbox_id
            recovery = reconciliation.recovery
            self.evidence.append(recovery)
            self.reconciled.append(sandbox_id)
            assert recovery is not None
            kinds = {resource.kind for resource in recovery.resources}
            if "pvc-intent" in kinds and "pvc" not in kinds:
                raise TerminationVerificationError("the claim allocation is uncertain")
            return ()

    async def check() -> None:
        path = tmp_path / "crashed-preparation.sqlite3"
        sandbox_id = uuid.uuid4().hex
        name = f"{UncertainBackend.__module__}:{UncertainBackend.__qualname__}"
        owner = await _journal_process(path, sandbox_id, stage, name)
        try:
            await _process_command(owner, b"start")
            assert await _process_line(owner) == b"recorded"
            owner.kill()
            assert await asyncio.wait_for(owner.wait(), _HANG_GUARD) != 0
        finally:
            await _reap_journal_process(owner)
        backend = UncertainBackend()
        server = RemoteServer(
            RemoteServerConfiguration(
                backend,
                TokenAuthenticator(TokenAuthenticatorConfiguration({ALICE: "alice"})),
                journal=path,
            )
        )
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _HANG_GUARD
        while True:
            try:
                await server.start()
                break
            except SandboxBackendError as error:
                # Windows unlocks a killed process's byte-range locks asynchronously.
                if sys.platform != "win32" or "owned" not in str(error):
                    raise
                if loop.time() >= deadline:
                    raise
                await asyncio.sleep(0.05)
        if stage == "confirmed":
            await server.close()
            assert await unreconciled_sessions(UnreconciledSessionsRequest(path)) == ()
        else:
            # The uncertain claim keeps the session, its capacity and the journal owned.
            assert sandbox_id in server._unreconciled
            with pytest.raises(TerminationVerificationError, match="remain unreconciled"):
                await server.close()
            await _exit_retaining_server(server, path)
            [unreconciled] = await unreconciled_sessions(UnreconciledSessionsRequest(path))
            assert unreconciled.sandbox_id == sandbox_id
        # Shutdown retries an unreconciled session; every attempt sees the same evidence.
        evidence = backend.evidence[0]
        assert len(backend.evidence) == (1 if stage == "confirmed" else 2)
        assert all(attempt == evidence for attempt in backend.evidence)
        assert evidence is not None
        assert not evidence.ready
        expected = {RecoveryResource("pvc-intent", "claim")}
        if stage == "confirmed":
            expected.add(RecoveryResource("pvc", "claim", "uid"))
        assert set(evidence.resources) == expected

    asyncio.run(check())


@pytest.mark.skipif(os.name != "posix", reason="POSIX modes do not represent Windows ACLs")
def test_journal_requires_private_storage_and_protects_sidecars(tmp_path: Path) -> None:
    async def check() -> None:
        path = tmp_path / "private.sqlite3"
        journal = Journal(path)
        await journal.open()
        try:
            for name in (path.name, path.name + ".lock", path.name + "-wal", path.name + "-shm"):
                assert stat.S_IMODE((tmp_path / name).stat().st_mode) & 0o077 == 0
        finally:
            await journal.close()

        unsafe = tmp_path / "unsafe"
        unsafe.mkdir(mode=0o755)
        unsafe.chmod(0o755)
        refused = Journal(unsafe / "journal.sqlite3")
        with pytest.raises(SandboxBackendError, match=r"directory.*private"):
            await refused.open()
        assert not (unsafe / "journal.sqlite3").exists()

        existing = tmp_path / "existing.sqlite3"
        existing.write_bytes(b"existing journal")
        existing.chmod(0o644)
        refused = Journal(existing)
        with pytest.raises(SandboxBackendError, match=r"files.*private"):
            await refused.open()
        assert existing.read_bytes() == b"existing journal"

    asyncio.run(check())


@pytest.mark.skipif(os.name != "posix", reason="POSIX modes do not represent Windows ACLs")
def test_journal_refuses_a_replaceable_ancestor(tmp_path: Path) -> None:
    ancestor = tmp_path / "shared"
    ancestor.mkdir(mode=0o777)
    ancestor.chmod(0o777)
    private = ancestor / "private"
    private.mkdir(mode=0o700)

    async def check() -> None:
        journal = Journal(private / "journal.sqlite3")
        with pytest.raises(SandboxBackendError, match=r"ancestors.*replacement"):
            await journal.open()
        assert not (private / "journal.sqlite3").exists()

    asyncio.run(check())


@pytest.mark.skipif(sys.platform != "win32", reason="requires Windows file ACLs")
@pytest.mark.parametrize("target", ["directory", "database", "wal", "lock"])
def test_windows_journal_rejects_untrusted_access(tmp_path: Path, target: str) -> None:
    private = tmp_path / "journal-storage"
    private.mkdir()
    journal_path = private / "journal.sqlite3"
    candidate = {
        "directory": private,
        "database": journal_path,
        "wal": private / "journal.sqlite3-wal",
        "lock": private / "journal.sqlite3.lock",
    }[target]
    if target != "directory":
        candidate.write_bytes(b"unchanged")
    executable = str(Path(os.environ["SYSTEMROOT"]) / "System32" / "icacls.exe")
    access = "*S-1-1-0:(OI)(CI)F" if target == "directory" else "*S-1-1-0:F"
    try:
        subprocess.run(
            [executable, str(candidate), "/grant", access], capture_output=True, check=True
        )

        async def check() -> None:
            journal = Journal(journal_path)
            with pytest.raises(SandboxBackendError, match="DACL is not private"):
                await journal.open()
            if target != "directory":
                assert candidate.read_bytes() == b"unchanged"
            else:
                assert not journal_path.exists()
            await journal.close()

        asyncio.run(check())
    finally:
        subprocess.run(
            [executable, str(candidate), "/remove:g", "*S-1-1-0"],
            capture_output=True,
            check=True,
        )


@pytest.mark.skipif(sys.platform != "win32", reason="requires Windows file ACLs")
def test_windows_journal_refuses_an_ancestor_with_delete_child(tmp_path: Path) -> None:
    ancestor = tmp_path / "ancestor"
    ancestor.mkdir()
    private = ancestor / "private"
    private.mkdir()
    executable = str(Path(os.environ["SYSTEMROOT"]) / "System32" / "icacls.exe")
    try:
        subprocess.run(
            [executable, str(ancestor), "/grant", "*S-1-1-0:(DC)"],
            capture_output=True,
            check=True,
        )

        async def check() -> None:
            journal = Journal(private / "journal.sqlite3")
            with pytest.raises(SandboxBackendError, match="ancestor DACL allows replacement"):
                await journal.open()
            assert not (private / "journal.sqlite3").exists()
            await journal.close()

        asyncio.run(check())
    finally:
        subprocess.run(
            [executable, str(ancestor), "/remove:g", "*S-1-1-0"],
            capture_output=True,
            check=True,
        )


def test_journal_refuses_a_symlink_without_modifying_its_target(tmp_path: Path) -> None:
    target = tmp_path / "unrelated"
    target.write_bytes(b"unchanged")
    link = tmp_path / "journal.sqlite3"
    try:
        link.symlink_to(target)
    except OSError:
        pytest.skip("file symlinks require filesystem permission or Windows privilege")

    async def check() -> None:
        journal = Journal(link)
        with pytest.raises(SandboxBackendError, match="links or special files"):
            await journal.open()
        assert target.read_bytes() == b"unchanged"
        await journal.close()

    asyncio.run(check())


def test_journal_refuses_a_hard_link_without_modifying_its_target(tmp_path: Path) -> None:
    target = tmp_path / "unrelated"
    target.write_bytes(b"unchanged")
    link = tmp_path / "journal.sqlite3"
    try:
        os.link(target, link)
    except OSError:
        pytest.skip("the filesystem does not permit hard links")

    async def check() -> None:
        journal = Journal(link)
        with pytest.raises(SandboxBackendError, match="links or special files"):
            await journal.open()
        assert target.read_bytes() == b"unchanged"
        await journal.close()

    asyncio.run(check())


def test_sqlite_backup_restores_a_consistent_journal(tmp_path: Path) -> None:
    async def check() -> None:
        path = tmp_path / "source.sqlite3"
        backup = tmp_path / "backup.sqlite3"
        journal = Journal(path)
        await journal.open()
        sandbox_id = uuid.uuid4().hex
        try:
            await journal.begin_operation("alice", "key", "digest", sandbox_id)
            await journal.set_session(sandbox_id, "cleanup_pending")

            def snapshot() -> None:
                source = sqlite3.connect(path)
                destination = sqlite3.connect(backup)
                try:
                    source.backup(destination)
                    assert destination.execute("PRAGMA integrity_check").fetchone() == ("ok",)
                finally:
                    destination.close()
                    source.close()

            await asyncio.to_thread(snapshot)
        finally:
            await journal.close()
        if os.name == "posix":
            backup.chmod(0o600)
        restored = Journal(backup)
        await restored.open()
        try:
            record = await restored.session(sandbox_id)
            assert record is not None
            assert record.state == "cleanup_pending"
        finally:
            await restored.close()

    asyncio.run(check())


def test_journal_close_waits_for_cancelled_worker(tmp_path: Path) -> None:
    async def check() -> None:
        journal = Journal(tmp_path / "journal-worker.sqlite3")
        await journal.open()
        started = threading.Event()
        release = threading.Event()

        def action(connection: Any) -> None:
            started.set()
            if not release.wait(5):
                raise TimeoutError("test worker was not released")
            connection.execute("SELECT 1")

        operation = asyncio.create_task(journal._run(action))
        closing: asyncio.Task[None] | None = None
        try:
            assert await asyncio.to_thread(started.wait, 2)
            operation.cancel()
            closing = asyncio.create_task(journal.close())
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(asyncio.shield(closing), 0.1)
            contender = Journal(tmp_path / "journal-worker.sqlite3")
            with pytest.raises(SandboxBackendError, match=r"journal.*owned"):
                await contender.open()
        finally:
            release.set()
            await asyncio.gather(
                operation, *(() if closing is None else (closing,)), return_exceptions=True
            )
            await journal.close()
        assert operation.cancelled()

    asyncio.run(check())


def test_journal_failed_close_retains_connection_for_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def check() -> None:
        journal = Journal(tmp_path / "journal-close.sqlite3")
        await journal.open()
        original = asyncio.to_thread
        failing = True

        async def thread(function: Any, *args: Any, **kwargs: Any) -> Any:
            if failing and getattr(function, "__name__", "") == "close":
                raise OSError("injected journal close failure")
            return await original(function, *args, **kwargs)

        monkeypatch.setattr(asyncio, "to_thread", thread)
        try:
            with pytest.raises(OSError, match="injected journal close failure"):
                await journal.close()
            assert await journal.unfinished_sessions() == ()
        finally:
            failing = False
            await journal.close()

    asyncio.run(check())


def test_remote_configurations_are_single_validated_objects(tmp_path: Path) -> None:
    endpoints = [RemoteEndpoint("https://a.example", ALICE)]
    configuration = RemoteBackendConfiguration(endpoints)
    endpoints.append(RemoteEndpoint("https://b.example", ALICE))
    assert configuration.endpoints == (RemoteEndpoint("https://a.example", ALICE),)
    with pytest.raises(ValueError, match="distinct"):
        RemoteBackendConfiguration([endpoints[0], endpoints[0]])
    with pytest.raises(ValueError, match="request_timeout"):
        RemoteBackendConfiguration(endpoints, request_timeout=True)
    with pytest.raises(TypeError, match="RemoteBackendConfiguration"):
        RemoteBackend(endpoints)  # pyrefly: ignore[bad-argument-type]
    with pytest.raises(TypeError, match="journal"):
        RemoteServerConfiguration(
            ServedBackend(),
            TokenAuthenticator(TokenAuthenticatorConfiguration({ALICE: "alice"})),
            journal=None,  # pyrefly: ignore[bad-argument-type]
        )
    with pytest.raises(TypeError, match="RemoteServerConfiguration"):
        RemoteServer(ServedBackend())  # pyrefly: ignore[bad-argument-type]
    with pytest.raises(ValueError, match="owner"):
        RemoteAdmissionRequest("", SandboxPolicy())
    assert "evidence" not in repr(UnreconciledSessionResolution(tmp_path / "j", "id", "secret"))


def test_configuration_is_validated(tmp_path: Path) -> None:
    authenticator = TokenAuthenticator(TokenAuthenticatorConfiguration({ALICE: "alice"}))
    with pytest.raises(ValueError, match="ssl_context"):
        RemoteServer(
            RemoteServerConfiguration(
                ServedBackend(),
                authenticator,
                journal=tmp_path / "j",
                host="0.0.0.0",  # noqa: S104 - refused without TLS
            )
        )
    with pytest.raises(ValueError, match="lease_seconds"):
        RemoteServer(
            RemoteServerConfiguration(
                ServedBackend(), authenticator, journal=tmp_path / "j", lease_seconds=1
            )
        )
    with pytest.raises(ValueError, match="https"):
        RemoteEndpoint("http://example.com", ALICE)
    with pytest.raises(ValueError, match="credentials"):
        RemoteEndpoint("https://user:pw@example.com", ALICE)
    with pytest.raises(ValueError, match="distinct"):
        RemoteBackend(RemoteBackendConfiguration([RemoteEndpoint("https://a.test", ALICE)] * 2))
    assert ALICE not in repr(RemoteEndpoint("https://a.test", ALICE))


# Loopback protocol


def test_remote_run_streams_stdin_stdout_stderr_and_exit_code(tmp_path: Path) -> None:
    async def check() -> None:
        backend = ServedBackend()
        async with serving(tmp_path, backend) as server:
            remote = RemoteBackend(RemoteBackendConfiguration([RemoteEndpoint(server.url, ALICE)]))
            report = await remote.discover()
            assert report.available
            assert report.capabilities[Capability.SNAPSHOTS].state is CapabilityState.UNSUPPORTED
            async with (
                Sandbox(SandboxConfiguration(backend=remote)) as sandbox,
                await sandbox.create(
                    SandboxCreateRequest(policy=SandboxPolicy(termination=QUICK))
                ) as instance,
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
            remote = RemoteBackend(RemoteBackendConfiguration([RemoteEndpoint(server.url, ALICE)]))
            async with (
                Sandbox(SandboxConfiguration(backend=remote)) as sandbox,
                await sandbox.create(
                    SandboxCreateRequest(policy=SandboxPolicy(termination=QUICK))
                ) as instance,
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
    async def authenticate(self, request: AuthenticationRequest, /) -> str | None:
        token = request.token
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
    async def authenticate(self, request: AuthenticationRequest, /) -> str | None:
        if self.error is not None:
            raise self.error
        return self.owner  # pyrefly: ignore[bad-return]


def test_custom_authenticator_conforms_and_partitions_owners(tmp_path: Path) -> None:
    async def check() -> None:
        auth = ExpiringAuthenticator(b"k" * 32)
        alice, bob = auth.issue("alice", 2_000), auth.issue("bob", 2_000)
        expired = auth.issue("alice", 500)
        forged = ExpiringAuthenticator(b"x" * 32).issue("alice", 2_000)
        await check_authenticator(
            AuthenticatorCheck(auth, {alice: "alice", bob: "bob"}, [expired, forged])
        )
        with pytest.raises(ValueError, match="invalid tokens"):
            AuthenticatorCheck(auth, {alice: "alice"}, [""])
        with pytest.raises(ValueError, match="valid tokens"):
            AuthenticatorCheck(auth, {"": "alice"}, [])
        with pytest.raises(ConformanceError):
            await check_authenticator(AuthenticatorCheck(auth, {expired: "alice"}, []))
        with pytest.raises(ConformanceError):
            await check_authenticator(AuthenticatorCheck(FixedOwner("alice"), {alice: "alice"}, []))
        with pytest.raises(TypeError):
            await check_authenticator(AuthenticatorCheck(object(), {alice: "alice"}, []))
        with pytest.raises(ValueError, match="valid token"):
            await check_authenticator(AuthenticatorCheck(auth, {}, []))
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


def test_raising_authenticator_fails_closed(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    async def check() -> None:
        backend = ServedBackend()
        failing = FixedOwner(error=RuntimeError("identity provider unavailable"))
        async with serving(tmp_path, backend, authenticator=failing) as server:
            status, body = await call(server, "POST", "/v1/sessions", policy_body(), headers=key())
            assert status == 500
            assert "identity provider" not in body["error"]["message"]
            assert backend.sessions == {}
            assert "identity provider unavailable" not in caplog.text

    asyncio.run(check())


@pytest.mark.parametrize("operation", ["heartbeat", "force"])
def test_remote_client_logs_redact_failure_details(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, operation: str
) -> None:
    async def check() -> None:
        called = asyncio.Event()
        async with aiohttp.ClientSession() as http:
            api = _Api(RemoteEndpoint("https://example.test", ALICE), http, None)

            async def fail_call(
                method: str,
                path: str,
                body: _wire.JSON | None = None,
                *,
                timeout: float,  # noqa: ASYNC109 - matches the HTTP exchange contract
                headers: dict[str, str] | None = None,
            ) -> _wire.JSON:
                called.set()
                raise RuntimeError("sensitive remote failure detail")

            async def finish_termination(
                method: str, path: str, body: _wire.JSON | None, deadline: float
            ) -> _wire.JSON:
                await called.wait()
                return _wire.encode_report(
                    TerminationReport("remote/execution", 0, 0, "terminated", True, ())
                )

            monkeypatch.setattr(api, "call", fail_call)
            monkeypatch.setattr(api, "retry", finish_termination)
            session = _RemoteSession(
                api,
                {"session": "a" * 32, "lease_seconds": 3.0},
                SandboxPolicy(),
                "python",
                1.0,
            )
            try:
                if operation == "heartbeat":
                    session._lease = 0.003
                    await asyncio.wait_for(called.wait(), 2.0)
                else:
                    force = asyncio.Event()
                    force.set()
                    await session.terminate(
                        BoundaryTerminationRequest(
                            session._boundary("b" * 32, "c" * 32), QUICK, force
                        )
                    )
                assert "RuntimeError" in caplog.text
                assert "sensitive remote failure detail" not in caplog.text
            finally:
                session._heartbeat.cancel()
                await asyncio.gather(session._heartbeat, return_exceptions=True)

    asyncio.run(check())


def test_remote_failure_responses_redact_backend_messages_and_reports() -> None:
    marker = "sensitive-backend-detail"
    report = TerminationReport(marker, 2, 3, "unknown", False, (marker,))
    error = TerminationVerificationError(marker, report)
    public_id = f"{uuid.uuid4().hex}/{uuid.uuid4().hex}"

    status, body = server_module._failure_body(error, boundary_id=public_id)
    assert status == 500
    detail = body["error"]
    assert isinstance(detail, dict)
    assert detail["type"] == "verification"
    assert marker not in str(body)
    encoded_report = detail["report"]
    assert isinstance(encoded_report, dict)
    assert encoded_report["boundary_id"] == public_id
    assert encoded_report["state"] == "unknown"
    assert encoded_report["resources_released"] is False

    _, body = server_module._failure_body(error)
    detail = body["error"]
    assert isinstance(detail, dict)
    assert "report" not in detail
    assert marker not in str(body)

    status, body = server_module._failure_body(SandboxBackendError(marker))
    assert status == 502
    detail = body["error"]
    assert isinstance(detail, dict)
    assert detail["type"] == "backend"
    assert marker not in str(body)


def test_nested_uncertain_cleanup_takes_precedence_over_capability_failure() -> None:
    report = TerminationReport("internal-boundary", 1, 1, "unknown", False)
    error = ExceptionGroup(
        "preparation and cleanup",
        [
            SandboxCapabilityError("policy refused"),
            ExceptionGroup("cleanup", [TerminationVerificationError("cleanup unknown", report)]),
        ],
    )
    public_id = f"{uuid.uuid4().hex}/{uuid.uuid4().hex}"
    status, body = server_module._failure_body(error, boundary_id=public_id)
    assert status == 500
    detail = body["error"]
    assert isinstance(detail, dict)
    assert detail["type"] == "verification"
    encoded_report = detail["report"]
    assert isinstance(encoded_report, dict)
    assert encoded_report["state"] == "unknown"
    assert encoded_report["boundary_id"] == public_id


@pytest.mark.parametrize("cleanup", [OSError("cleanup failed"), asyncio.CancelledError()])
def test_grouped_preparation_failure_is_not_a_definitive_capability_rejection(
    cleanup: BaseException,
) -> None:
    error = BaseExceptionGroup(
        "preparation and cleanup", [SandboxCapabilityError("policy refused"), cleanup]
    )
    status, body = server_module._failure_body(error)
    assert status == 500
    detail = body["error"]
    assert isinstance(detail, dict)
    assert detail["type"] == "verification"


def test_remote_middleware_propagates_actual_cancellation(tmp_path: Path) -> None:
    async def check() -> None:
        server = RemoteServer(
            RemoteServerConfiguration(
                ServedBackend(),
                TokenAuthenticator(TokenAuthenticatorConfiguration({ALICE: "alice"})),
                journal=tmp_path / "middleware.sqlite3",
            )
        )
        entered = asyncio.Event()

        async def handler(_: server_module.web.Request) -> server_module.web.StreamResponse:
            entered.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError as error:
                raise BaseExceptionGroup(
                    "cancelled cleanup", [error, OSError("cleanup")]
                ) from error
            raise AssertionError("unreachable")

        request = make_mocked_request("GET", "/v1/attach")
        task = asyncio.ensure_future(server._middleware()(request, handler))
        await asyncio.wait_for(entered.wait(), 2)
        task.cancel()
        with pytest.raises(BaseExceptionGroup) as caught:
            await task
        assert caught.group_contains(asyncio.CancelledError)
        assert caught.group_contains(OSError)

    asyncio.run(check())


@pytest.mark.parametrize("cleanup", ["verification", "oserror", "cancelled"])
def test_nested_uncertain_preparation_never_fails_over(
    tmp_path: Path, cleanup: str, caplog: pytest.LogCaptureFixture
) -> None:
    class UncertainBackend(ServedBackend):
        @override
        async def prepare(self, preparation: PreparationRequest, /) -> ClosingSession:
            failure: BaseException
            if cleanup == "verification":
                failure = TerminationVerificationError("cleanup outcome is unknown")
            elif cleanup == "cancelled":
                failure = asyncio.CancelledError("sensitive cancellation detail")
            else:
                failure = OSError("sensitive cleanup detail")
            raise BaseExceptionGroup(
                "preparation and cleanup",
                [
                    SandboxCapabilityError("policy refused"),
                    BaseExceptionGroup("cleanup", [failure]),
                ],
            )

    async def check() -> None:
        uncertain = UncertainBackend()
        spare = ServedBackend()
        async with serving(tmp_path, uncertain) as first, serving(tmp_path, spare) as second:
            remote = RemoteBackend(
                RemoteBackendConfiguration(
                    [RemoteEndpoint(first.url, ALICE), RemoteEndpoint(second.url, ALICE)],
                    placement=PriorityPlacement(PriorityPlacementConfiguration({first.url: 1})),
                )
            )
            sandbox_id = uuid.uuid4().hex
            with pytest.raises(TerminationVerificationError, match="acceptance"):
                await remote.prepare(
                    PreparationRequest(SandboxPolicy(termination=QUICK), sandbox_id)
                )
            assert spare.sessions == {}
            assert "sensitive cleanup detail" not in caplog.text
            assert "sensitive cancellation detail" not in caplog.text
            with pytest.raises(TerminationVerificationError):
                await remote.reconcile(ReconciliationRequest(sandbox_id, QUICK))
            await first._start_reconciliation()
            await remote.reconcile(ReconciliationRequest(sandbox_id, QUICK))
            assert len(uncertain.reconciled) == 1

    asyncio.run(check())


def test_wire_validation_does_not_expose_underlying_value_error() -> None:
    def fail() -> None:
        raise ValueError("sensitive-validation-detail")

    with pytest.raises(_wire.WireError, match="invalid request") as caught:
        _wire._build(fail, "request")
    assert "sensitive-validation-detail" not in str(caught.value)
    assert isinstance(caught.value.__cause__, ValueError)


@pytest.mark.parametrize("fails", [False, True])
def test_remote_termination_reports_withhold_backend_details(tmp_path: Path, fails: bool) -> None:
    class SensitiveSession(ClosingSession):
        should_fail = fails

        @override
        async def terminate(self, termination: BoundaryTerminationRequest, /) -> TerminationReport:
            boundary = termination.boundary
            if self.should_fail:
                report = TerminationReport(
                    boundary.boundary_id, 1, 2, "unknown", False, ("sensitive-report-detail",)
                )
                raise TerminationVerificationError("sensitive-error-detail", report)
            return TerminationReport(
                boundary.boundary_id, 1, 2, "terminated", True, ("sensitive-report-detail",)
            )

    class SensitiveBackend(ServedBackend):
        @override
        async def prepare(self, preparation: PreparationRequest, /) -> ClosingSession:
            sandbox_id = preparation.sandbox_id
            session = SensitiveSession()
            self.sessions[sandbox_id] = session
            return session

    async def check() -> None:
        backend = SensitiveBackend()
        async with serving(tmp_path, backend) as server:
            _, created = await call(server, "POST", "/v1/sessions", policy_body(), headers=key())
            session_id = created["session"]
            execution_id = uuid.uuid4().hex
            path = f"/v1/sessions/{session_id}/executions"
            body = {"execution": execution_id, "request": _wire.encode_request(request("pass"))}
            assert (await call(server, "POST", path, body))[0] == 200
            termination = f"{path}/{execution_id}/terminate"
            policy = {"policy": _wire.encode_termination_policy(QUICK)}
            status, body = await call(server, "POST", termination, policy)
            assert status == (500 if fails else 200)
            assert "sensitive-" not in str(body)
            report = body["error"]["report"] if fails else body
            assert report["boundary_id"] == f"{session_id}/{execution_id}"
            assert report["state"] == ("unknown" if fails else "terminated")
            assert report["resources_released"] is (not fails)
            session = backend.sessions[session_id]
            assert isinstance(session, SensitiveSession)
            session.should_fail = False

    asyncio.run(check())


def test_remote_preparation_error_does_not_persist_backend_message(tmp_path: Path) -> None:
    class FailingBackend(ServedBackend):
        @override
        async def prepare(self, preparation: PreparationRequest, /) -> ClosingSession:
            raise SandboxBackendError("sensitive-backend-detail")

    async def check() -> None:
        async with serving(tmp_path, FailingBackend()) as server:
            headers = key()
            status, body = await call(
                server, "POST", "/v1/sessions", policy_body(), headers=headers
            )
            assert status == 502
            assert body["error"]["type"] == "backend"
            assert "sensitive-backend-detail" not in str(body)
            operation = await server._journal.operation("alice", headers["Idempotency-Key"])
            assert operation is not None
            assert "sensitive-backend-detail" not in str(operation.response)
            replay_status, replay = await call(
                server, "POST", "/v1/sessions", policy_body(), headers=headers
            )
            assert replay_status == status
            assert replay == body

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


def test_reconciled_unaccepted_key_is_tombstoned_per_owner(tmp_path: Path) -> None:
    async def check() -> None:
        backend = ServedBackend()
        async with serving(tmp_path, backend) as server:
            operation = uuid.uuid4().hex
            path = f"/v1/operations/{operation}/reconcile"
            status, response = await call(server, "POST", path, policy_body(), token=BOB)
            assert status == 200
            assert response["released"] is True
            status, created = await call(
                server,
                "POST",
                "/v1/sessions",
                policy_body(),
                headers={"Idempotency-Key": operation},
            )
            assert status == 200
            status, _ = await call(
                server,
                "POST",
                "/v1/sessions",
                policy_body(),
                token=BOB,
                headers={"Idempotency-Key": operation},
            )
            assert status == 409
            assert (await call(server, "POST", path, policy_body(), token=BOB))[0] == 200
            assert server.open_sessions == 1
            assert (await call(server, "POST", path, policy_body()))[0] == 200
            assert server.open_sessions == 0
            assert backend.sessions[created["session"]].closed == 1

    asyncio.run(check())


def test_pending_idempotency_key_refuses_a_different_policy(tmp_path: Path) -> None:
    class GatedBackend(ServedBackend):
        def __init__(self) -> None:
            super().__init__()
            self.started = asyncio.Event()
            self.gate = asyncio.Event()

        @override
        async def prepare(self, preparation: PreparationRequest, /) -> ClosingSession:
            policy = preparation.policy
            sandbox_id = preparation.sandbox_id
            self.started.set()
            await self.gate.wait()
            return await super().prepare(PreparationRequest(policy, sandbox_id))

    async def check() -> None:
        backend = GatedBackend()
        async with serving(tmp_path, backend) as server:
            operation = {"Idempotency-Key": uuid.uuid4().hex}
            creating = asyncio.create_task(
                call(server, "POST", "/v1/sessions", policy_body(), headers=operation)
            )
            await backend.started.wait()
            try:
                status, _ = await call(
                    server,
                    "POST",
                    "/v1/sessions",
                    policy_body(SandboxPolicy(max_concurrent_executions=2)),
                    headers=operation,
                )
                assert status == 409
            finally:
                backend.gate.set()
            assert (await creating)[0] == 200

    asyncio.run(check())


def test_reconciling_pending_admission_has_a_bounded_wait(tmp_path: Path) -> None:
    class GatedBackend(ServedBackend):
        def __init__(self) -> None:
            super().__init__()
            self.started = asyncio.Event()
            self.release = asyncio.Event()
            self.attempts = 0

        @override
        async def prepare(self, preparation: PreparationRequest, /) -> ClosingSession:
            policy = preparation.policy
            sandbox_id = preparation.sandbox_id
            self.attempts += 1
            self.started.set()
            await self.release.wait()
            return await super().prepare(PreparationRequest(policy, sandbox_id))

    async def check() -> None:
        backend = GatedBackend()
        server = RemoteServer(
            RemoteServerConfiguration(
                backend,
                TokenAuthenticator(TokenAuthenticatorConfiguration({ALICE: "alice"})),
                journal=tmp_path / "pending-admission.sqlite3",
                termination=TerminationPolicy(cleanup_deadline=0.1),
            )
        )
        async with server:
            operation = uuid.uuid4().hex
            creating = asyncio.create_task(
                call(
                    server,
                    "POST",
                    "/v1/sessions",
                    policy_body(),
                    headers={"Idempotency-Key": operation},
                )
            )
            await asyncio.wait_for(backend.started.wait(), _HANG_GUARD)
            pending = server._pending["alice", operation]
            [sandbox_id] = server._preparing
            path = f"/v1/operations/{operation}/reconcile"
            try:
                status, response = await asyncio.wait_for(
                    call(server, "POST", path, policy_body()), 2
                )
                assert (status, response["error"]["type"]) == (500, "verification")
                assert server._pending["alice", operation] is pending
                assert not pending.done()
                assert server.open_sessions == 1
                record = await server._journal.session(sandbox_id)
                assert record is not None
                assert (record.owner, record.state) == ("alice", "preparing")
                assert backend.attempts == 1
            finally:
                backend.release.set()
                server._termination = TerminationPolicy(cleanup_deadline=5)
            status, created = await creating
            assert status == 200
            assert created["session"] == sandbox_id
            status, response = await call(server, "POST", path, policy_body())
            assert (status, response["released"]) == (200, True)
            assert backend.attempts == 1
            assert backend.sessions[sandbox_id].closed == 1
            assert server.open_sessions == 0

    asyncio.run(check())


def test_failed_session_cleanup_retains_owner_and_can_be_retried(tmp_path: Path) -> None:
    class FlakySession(ClosingSession):
        fail = True

        @override
        async def close(self) -> None:
            self.closed += 1
            if self.fail:
                raise SandboxBackendError("injected session cleanup failure")

    class FlakyBackend(ServedBackend):
        @override
        async def prepare(self, preparation: PreparationRequest, /) -> ClosingSession:
            sandbox_id = preparation.sandbox_id
            session = FlakySession()
            self.sessions[sandbox_id] = session
            return session

    async def check() -> None:
        backend = FlakyBackend()
        async with serving(tmp_path, backend) as server:
            status, created = await call(
                server, "POST", "/v1/sessions", policy_body(), headers=key()
            )
            assert status == 200
            sandbox_id = created["session"]
            session = backend.sessions[sandbox_id]
            assert isinstance(session, FlakySession)
            path = f"/v1/sessions/{sandbox_id}"
            try:
                status, body = await call(server, "DELETE", path)
                assert (status, body["error"]["type"]) == (502, "backend")
                assert sandbox_id in server.unreconciled
                assert server.open_sessions == 1
                assert session.closed == 1
                first_task = server._sessions[sandbox_id].closing
                assert first_task is not None
                assert first_task.done()
                record = await server._journal.session(sandbox_id)
                assert record is not None
                assert (record.owner, record.state) == ("alice", "unreconciled")
                assert (await call(server, "DELETE", path, token=BOB))[0] == 404
            finally:
                session.fail = False
            assert (await call(server, "DELETE", path))[0] == 200
            assert session.closed == 2
            assert sandbox_id not in server.unreconciled
            assert server.open_sessions == 0
            record = await server._journal.session(sandbox_id)
            assert record is not None
            assert record.state == "closed"
            assert (await call(server, "DELETE", path))[0] == 200
            assert session.closed == 2
            assert (await call(server, "DELETE", path, token=BOB))[0] == 404

    asyncio.run(check())


def test_remote_session_close_timeout_retains_one_owned_task(tmp_path: Path) -> None:
    class GatedSession(ClosingSession):
        def __init__(self) -> None:
            super().__init__()
            self.started = asyncio.Event()
            self.release = asyncio.Event()

        @override
        async def close(self) -> None:
            self.closed += 1
            self.started.set()
            await self.release.wait()

    class GatedBackend(ServedBackend):
        @override
        async def prepare(self, preparation: PreparationRequest, /) -> ClosingSession:
            sandbox_id = preparation.sandbox_id
            session = GatedSession()
            self.sessions[sandbox_id] = session
            return session

    async def check() -> None:
        backend = GatedBackend()
        server = RemoteServer(
            RemoteServerConfiguration(
                backend,
                TokenAuthenticator(TokenAuthenticatorConfiguration({ALICE: "alice"})),
                journal=tmp_path / "session-timeout.sqlite3",
                termination=TerminationPolicy(cleanup_deadline=0.1),
            )
        )
        await server.start()
        status, created = await call(server, "POST", "/v1/sessions", policy_body(), headers=key())
        assert status == 200
        sandbox_id = created["session"]
        session = backend.sessions[sandbox_id]
        assert isinstance(session, GatedSession)
        owned = server._sessions[sandbox_id]
        first = asyncio.create_task(server._close_session(owned))
        second: asyncio.Task[None] | None = None
        try:
            await asyncio.wait_for(session.started.wait(), _HANG_GUARD)
            cleanup = owned.closing
            assert cleanup is not None
            second = asyncio.create_task(server._close_session(owned))
            results = await asyncio.wait_for(
                asyncio.gather(first, second, return_exceptions=True), 2
            )
            assert all(isinstance(result, TerminationVerificationError) for result in results)
            assert all("still running" in str(result) for result in results)
            assert owned.closing is cleanup
            assert not cleanup.done()
            assert session.closed == 1
            assert server.open_sessions == 1
            assert sandbox_id in server.unreconciled
            record = await server._journal.session(sandbox_id)
            assert record is not None
            assert (record.owner, record.state) == ("alice", "cleanup_pending")
            session.release.set()
            await asyncio.wait_for(asyncio.shield(cleanup), _HANG_GUARD)
            assert session.closed == 1
            assert server.open_sessions == 0
            assert sandbox_id not in server.unreconciled
            record = await server._journal.session(sandbox_id)
            assert record is not None
            assert record.state == "closed"
        finally:
            session.release.set()
            await asyncio.gather(
                first, *(() if second is None else (second,)), return_exceptions=True
            )
            server._termination = TerminationPolicy(cleanup_deadline=5)
            await server.close()

    asyncio.run(check())


def test_cancelled_close_waiter_retains_pending_session_cleanup(tmp_path: Path) -> None:
    class GatedSession(ClosingSession):
        def __init__(self) -> None:
            super().__init__()
            self.started = asyncio.Event()
            self.release = asyncio.Event()

        @override
        async def close(self) -> None:
            self.closed += 1
            self.started.set()
            await self.release.wait()

    class GatedBackend(ServedBackend):
        @override
        async def prepare(self, preparation: PreparationRequest, /) -> ClosingSession:
            sandbox_id = preparation.sandbox_id
            session = GatedSession()
            self.sessions[sandbox_id] = session
            return session

    async def check() -> None:
        backend = GatedBackend()
        server = RemoteServer(
            RemoteServerConfiguration(
                backend,
                TokenAuthenticator(TokenAuthenticatorConfiguration({ALICE: "alice"})),
                journal=tmp_path / "cancelled-close.sqlite3",
                # The cancelled waiter still waits out this deadline (wait_until absorbs
                # cancellation), so it must exceed session start-up but stay well below
                # the hang guard.
                termination=TerminationPolicy(cleanup_deadline=1),
            )
        )
        await server.start()
        _, created = await call(server, "POST", "/v1/sessions", policy_body(), headers=key())
        sandbox_id = created["session"]
        session = backend.sessions[sandbox_id]
        assert isinstance(session, GatedSession)
        owned = server._sessions[sandbox_id]
        waiter = asyncio.create_task(server._close_session(owned))
        try:
            await asyncio.wait_for(session.started.wait(), _HANG_GUARD)
            cleanup = owned.closing
            assert cleanup is not None
            waiter.cancel()
            with pytest.raises(BaseExceptionGroup) as caught:
                await asyncio.wait_for(asyncio.shield(waiter), _HANG_GUARD)
            assert caught.group_contains(asyncio.CancelledError)
            assert caught.group_contains(TerminationVerificationError)
            assert owned.closing is cleanup
            assert not cleanup.done()
            assert session.closed == 1
            assert server.open_sessions == 1
            assert sandbox_id in server.unreconciled
            record = await server._journal.session(sandbox_id)
            assert record is not None
            assert record.state == "cleanup_pending"
            session.release.set()
            await asyncio.wait_for(asyncio.shield(cleanup), 2)
            assert session.closed == 1
            assert server.open_sessions == 0
        finally:
            session.release.set()
            await asyncio.gather(waiter, return_exceptions=True)
            server._termination = TerminationPolicy(cleanup_deadline=5)
            await server.close()

    asyncio.run(check())


def test_execution_termination_waiters_are_bounded_and_share_one_task(tmp_path: Path) -> None:
    class GatedBackend(ServedBackend):
        @override
        async def prepare(self, preparation: PreparationRequest, /) -> ClosingSession:
            sandbox_id = preparation.sandbox_id
            session = ClosingSession()
            session.terminate_gate = asyncio.Event()
            self.sessions[sandbox_id] = session
            return session

    async def check() -> None:
        backend = GatedBackend()
        server = RemoteServer(
            RemoteServerConfiguration(
                backend,
                TokenAuthenticator(TokenAuthenticatorConfiguration({ALICE: "alice"})),
                journal=tmp_path / "execution-timeout.sqlite3",
                termination=TerminationPolicy(cleanup_deadline=0.1),
            )
        )
        await server.start()
        _, created = await call(server, "POST", "/v1/sessions", policy_body(), headers=key())
        sandbox_id = created["session"]
        session = backend.sessions[sandbox_id]
        assert session.terminate_gate is not None
        execution_id = uuid.uuid4().hex
        base = f"/v1/sessions/{sandbox_id}/executions"
        body = {"execution": execution_id, "request": _wire.encode_request(request("pass"))}
        assert (await call(server, "POST", base, body))[0] == 200
        termination_path = f"{base}/{execution_id}/terminate"
        policy = {"policy": _wire.encode_termination_policy(QUICK)}
        first = asyncio.create_task(call(server, "POST", termination_path, policy))
        second: asyncio.Task[tuple[int, Any]] | None = None
        try:
            await asyncio.wait_for(session.terminating.wait(), 2)
            execution = server._sessions[sandbox_id].executions[execution_id]
            cleanup = execution.termination
            assert cleanup is not None
            second = asyncio.create_task(call(server, "POST", termination_path, policy))
            results = await asyncio.wait_for(
                asyncio.gather(asyncio.shield(first), asyncio.shield(second)), 2
            )
            assert [(status, body["error"]["type"]) for status, body in results] == [
                (500, "verification"),
                (500, "verification"),
            ]
            assert execution.termination is cleanup
            assert not cleanup.done()
            assert session.terminations == 1
            assert server.open_sessions == 1
            record = await server._journal.session(sandbox_id)
            assert record is not None
            assert record.state == "open"
            session.terminate_gate.set()
            report = await asyncio.wait_for(asyncio.shield(cleanup), 2)
            assert report.resources_released
            status, result = await call(server, "POST", termination_path, policy)
            assert status == 200
            assert _wire.decode_report(result).resources_released
            assert session.terminations == 1
        finally:
            session.terminate_gate.set()
            await asyncio.gather(
                first, *(() if second is None else (second,)), return_exceptions=True
            )
            server._termination = TerminationPolicy(cleanup_deadline=5)
            await server.close()

    asyncio.run(check())


def test_expired_leases_close_independently_when_one_backend_stalls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class LeaseSession(ClosingSession):
        def __init__(self, blocked: bool) -> None:
            super().__init__()
            self.blocked = blocked
            self.started = asyncio.Event()
            self.release = asyncio.Event()
            self.finished = asyncio.Event()

        @override
        async def close(self) -> None:
            self.closed += 1
            self.started.set()
            if self.blocked:
                await self.release.wait()
            self.finished.set()

    class LeaseBackend(ServedBackend):
        @override
        async def prepare(self, preparation: PreparationRequest, /) -> ClosingSession:
            sandbox_id = preparation.sandbox_id
            session = LeaseSession(blocked=not self.sessions)
            self.sessions[sandbox_id] = session
            return session

    async def check() -> None:
        monkeypatch.setattr(server_module, "_MAINTENANCE_INTERVAL", 0.02)
        backend = LeaseBackend()
        server = RemoteServer(
            RemoteServerConfiguration(
                backend,
                TokenAuthenticator(TokenAuthenticatorConfiguration({ALICE: "alice"})),
                journal=tmp_path / "independent-leases.sqlite3",
                max_sessions=2,
                termination=TerminationPolicy(cleanup_deadline=0.1),
            )
        )
        await server.start()
        first = await call(server, "POST", "/v1/sessions", policy_body(), headers=key())
        second = await call(server, "POST", "/v1/sessions", policy_body(), headers=key())
        assert first[0] == second[0] == 200
        first_id, second_id = first[1]["session"], second[1]["session"]
        stalled = backend.sessions[first_id]
        independent = backend.sessions[second_id]
        assert isinstance(stalled, LeaseSession)
        assert isinstance(independent, LeaseSession)
        first_owned = server._sessions[first_id]
        second_owned = server._sessions[second_id]
        first_owned.lease_deadline = second_owned.lease_deadline = 0
        try:
            await asyncio.wait_for(stalled.started.wait(), _HANG_GUARD)
            cleanup = first_owned.closing
            assert cleanup is not None
            await asyncio.wait_for(independent.finished.wait(), _HANG_GUARD)
            assert second_owned.closing is not None
            await asyncio.wait_for(asyncio.shield(second_owned.closing), _HANG_GUARD)
            assert first_owned.closing is cleanup
            assert not cleanup.done()
            assert stalled.closed == independent.closed == 1
            assert server.open_sessions == 1
            record = await server._journal.session(first_id)
            assert record is not None
            assert record.state == "cleanup_pending"
            record = await server._journal.session(second_id)
            assert record is not None
            assert record.state == "closed"
            stalled.release.set()
            await asyncio.wait_for(asyncio.shield(cleanup), _HANG_GUARD)
            assert server.open_sessions == 0
        finally:
            stalled.release.set()
            server._termination = TerminationPolicy(cleanup_deadline=5)
            await server.close()

    asyncio.run(check())


def test_shutdown_starts_other_session_cleanup_before_a_stalled_session_finishes(
    tmp_path: Path,
) -> None:
    class ShutdownSession(ClosingSession):
        def __init__(self, blocked: bool) -> None:
            super().__init__()
            self.blocked = blocked
            self.started = asyncio.Event()
            self.release = asyncio.Event()

        @override
        async def close(self) -> None:
            self.closed += 1
            self.started.set()
            if self.blocked:
                await self.release.wait()

    class ShutdownBackend(ServedBackend):
        @override
        async def prepare(self, preparation: PreparationRequest, /) -> ClosingSession:
            sandbox_id = preparation.sandbox_id
            session = ShutdownSession(blocked=not self.sessions)
            self.sessions[sandbox_id] = session
            return session

    async def check() -> None:
        backend = ShutdownBackend()
        server = RemoteServer(
            RemoteServerConfiguration(
                backend,
                TokenAuthenticator(TokenAuthenticatorConfiguration({ALICE: "alice"})),
                journal=tmp_path / "shutdown-isolation.sqlite3",
                termination=TerminationPolicy(cleanup_deadline=1),
            )
        )
        await server.start()
        first = await call(server, "POST", "/v1/sessions", policy_body(), headers=key())
        second = await call(server, "POST", "/v1/sessions", policy_body(), headers=key())
        first_id, second_id = first[1]["session"], second[1]["session"]
        stalled = backend.sessions[first_id]
        independent = backend.sessions[second_id]
        assert isinstance(stalled, ShutdownSession)
        assert isinstance(independent, ShutdownSession)
        shutdown = asyncio.create_task(server.close())
        try:
            await asyncio.wait_for(stalled.started.wait(), _HANG_GUARD)
            await asyncio.wait_for(independent.started.wait(), _HANG_GUARD)
            with pytest.raises(TerminationVerificationError, match="still running"):
                await asyncio.wait_for(asyncio.shield(shutdown), 3)
            assert stalled.closed == 1
            assert independent.closed == 1
            assert server.open_sessions == 1
            assert server._journal_owned
            record = await server._journal.session(first_id)
            assert record is not None
            assert record.state == "cleanup_pending"
            record = await server._journal.session(second_id)
            assert record is not None
            assert record.state == "closed"
            cleanup = server._sessions[first_id].closing
            assert cleanup is not None
            assert not cleanup.done()
            stalled.release.set()
            await asyncio.wait_for(asyncio.shield(cleanup), 2)
            server._termination = TerminationPolicy(cleanup_deadline=5)
            await server.close()
            assert stalled.closed == 1
            assert independent.closed == 1
        finally:
            stalled.release.set()
            await asyncio.gather(shutdown, return_exceptions=True)
            server._termination = TerminationPolicy(cleanup_deadline=5)
            await server.close()

    asyncio.run(check())


def test_maintenance_failure_stops_admission_and_is_reported_on_shutdown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def check() -> None:
        server = RemoteServer(
            RemoteServerConfiguration(
                ServedBackend(),
                TokenAuthenticator(TokenAuthenticatorConfiguration({ALICE: "alice"})),
                journal=tmp_path / "maintenance-failure.sqlite3",
                termination=QUICK,
            )
        )
        entered = asyncio.Event()
        release = asyncio.Event()

        async def fail_maintenance() -> None:
            entered.set()
            await release.wait()
            raise SandboxBackendError("injected maintenance failure")

        monkeypatch.setattr(server, "_maintain", fail_maintenance)
        await server.start()
        maintenance = server._maintenance
        try:
            await asyncio.wait_for(entered.wait(), 2)
            assert maintenance is not None
            release.set()
            with pytest.raises(SandboxBackendError, match="maintenance failure"):
                await asyncio.wait_for(asyncio.shield(maintenance), 2)
            status, health = await call(server, "GET", "/v1/health")
            assert status == 200
            assert health["accepting"] is False
            status, body = await call(server, "POST", "/v1/sessions", policy_body(), headers=key())
            assert (status, body["error"]["type"]) == (409, "state")
            with pytest.raises(SandboxBackendError, match="maintenance failure"):
                await server.close()
            assert server._journal_owned
            await server.close()
            assert not server._journal_owned
        finally:
            release.set()
            if (
                maintenance is not None
                and maintenance.done()
                and server._maintenance is maintenance
            ):
                server._maintenance = None
            await server.close()

    asyncio.run(check())


@pytest.mark.parametrize("backend_failure", [False, True])
def test_session_cleanup_retains_backend_and_journal_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, backend_failure: bool
) -> None:
    class FlakySession(ClosingSession):
        fail = backend_failure

        @override
        async def close(self) -> None:
            self.closed += 1
            if self.fail:
                raise SandboxBackendError("injected session cleanup failure")

    class FlakyBackend(ServedBackend):
        @override
        async def prepare(self, preparation: PreparationRequest, /) -> ClosingSession:
            sandbox_id = preparation.sandbox_id
            session = FlakySession()
            self.sessions[sandbox_id] = session
            return session

    async def check() -> None:
        backend = FlakyBackend()
        async with serving(tmp_path, backend) as server:
            status, created = await call(
                server, "POST", "/v1/sessions", policy_body(), headers=key()
            )
            assert status == 200
            sandbox_id = created["session"]
            session = backend.sessions[sandbox_id]
            assert isinstance(session, FlakySession)
            path = f"/v1/sessions/{sandbox_id}"
            set_session = server._journal.set_session
            journal_fails = True

            async def fail_journal(
                sandbox_id: str, state: SessionState, reason: str | None = None
            ) -> None:
                if journal_fails and state == ("unreconciled" if backend_failure else "closed"):
                    raise OSError("injected journal failure")
                await set_session(sandbox_id, state, reason)

            monkeypatch.setattr(server._journal, "set_session", fail_journal)
            try:
                status, body = await call(server, "DELETE", path)
                assert status == 500
                assert body["error"]["type"] == ("verification" if backend_failure else "backend")
                assert sandbox_id in server.unreconciled
                assert server.open_sessions == 1
                assert session.closed == 1
                close_task = server._sessions[sandbox_id].closing
                assert close_task is not None
                assert close_task.done()
                error = close_task.exception()
                assert error is not None
                errors = exceptions(error)
                assert any(isinstance(item, OSError) for item in errors)
                if backend_failure:
                    assert any(isinstance(item, SandboxBackendError) for item in errors)
                record = await server._journal.session(sandbox_id)
                assert record is not None
                assert record.state == ("cleanup_pending" if backend_failure else "released")
            finally:
                journal_fails = False
                session.fail = False
            assert (await call(server, "DELETE", path))[0] == 200
            assert session.closed == (2 if backend_failure else 1)
            assert sandbox_id not in server.unreconciled
            assert server.open_sessions == 0
            record = await server._journal.session(sandbox_id)
            assert record is not None
            assert record.state == "closed"

    asyncio.run(check())


@pytest.mark.parametrize("cancelled", [False, True])
def test_preparation_preserves_failure_when_journal_update_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cancelled: bool
) -> None:
    class FailedPreparation(ServedBackend):
        @override
        async def prepare(self, preparation: PreparationRequest, /) -> ClosingSession:
            if cancelled:
                raise asyncio.CancelledError()
            raise SandboxBackendError("injected preparation failure")

    async def check() -> None:
        backend = FailedPreparation()
        async with serving(tmp_path, backend) as server:
            sandbox_id = uuid.uuid4().hex
            await server._journal.begin_operation("alice", "x" * 16, "d", sandbox_id)
            original = server._journal.finish_operation
            journal_fails = True

            async def fail_journal(
                owner: str, key: str, state: OperationState, response: _wire.JSON
            ) -> None:
                if journal_fails:
                    raise OSError("injected journal failure")
                await original(owner, key, state, response)

            monkeypatch.setattr(server._journal, "finish_operation", fail_journal)
            try:
                with pytest.raises(BaseExceptionGroup) as caught:
                    await server._prepare("alice", "x" * 16, sandbox_id, SandboxPolicy())
                errors = exceptions(caught.value)
                assert any(isinstance(item, OSError) for item in errors)
                expected = asyncio.CancelledError if cancelled else SandboxBackendError
                assert any(isinstance(item, expected) for item in errors)
                assert sandbox_id in server.unreconciled
            finally:
                journal_fails = False
            await server._start_reconciliation()
            assert sandbox_id not in server.unreconciled

    asyncio.run(check())


def test_recovery_ready_failure_retains_the_prepared_session_and_capacity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def check() -> None:
        backend = ServedBackend()
        async with serving(tmp_path, backend, max_sessions=1) as server:

            async def fail_ready(sandbox_id: str) -> None:
                raise OSError("injected recovery readiness failure")

            monkeypatch.setattr(server._journal, "recovery_ready", fail_ready)
            status, _ = await call(server, "POST", "/v1/sessions", policy_body(), headers=key())
            assert status == 500
            [sandbox_id] = backend.sessions
            assert sandbox_id in server.unreconciled
            assert server.open_sessions == 1
            assert backend.sessions[sandbox_id].closed == 0
            recovery = await server._journal.recovery(sandbox_id)
            assert recovery is not None
            assert not recovery.ready
            record = await server._journal.session(sandbox_id)
            assert record is not None
            assert record.state == "unreconciled"
            status, body = await call(server, "POST", "/v1/sessions", policy_body(), headers=key())
            assert (status, body["error"]["type"]) == (503, "capacity")
            assert (await call(server, "DELETE", f"/v1/sessions/{sandbox_id}"))[0] == 200
            assert backend.sessions[sandbox_id].closed == 1
            assert server.open_sessions == 0

    asyncio.run(check())


def test_boundary_evidence_failure_keeps_capacity_until_termination_is_verified(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def check() -> None:
        backend = ServedBackend()
        async with serving(tmp_path, backend, max_sessions=1) as server:
            _, created = await call(server, "POST", "/v1/sessions", policy_body(), headers=key())
            sandbox_id = created["session"]
            session = backend.sessions[sandbox_id]
            session.fail_termination = True

            async def fail_boundary(
                sandbox_id: str, execution_id: str, kind: str, name: str, identifier: str
            ) -> None:
                raise OSError("injected boundary evidence failure")

            monkeypatch.setattr(server._journal, "record_boundary", fail_boundary)
            execution_id = uuid.uuid4().hex
            status, _ = await call(
                server,
                "POST",
                f"/v1/sessions/{sandbox_id}/executions",
                {"execution": execution_id, "request": _wire.encode_request(request("pass"))},
            )
            assert status == 500
            recovery = await server._journal.recovery(sandbox_id)
            assert recovery is not None
            assert recovery.boundaries == (RecoveryBoundary(execution_id),)
            assert (await call(server, "DELETE", f"/v1/sessions/{sandbox_id}"))[0] == 500
            assert sandbox_id in server.unreconciled
            assert server.open_sessions == 1
            assert session.terminations == 1
            assert session.closed == 0
            status, body = await call(server, "POST", "/v1/sessions", policy_body(), headers=key())
            assert (status, body["error"]["type"]) == (503, "capacity")
            session.fail_termination = False
            assert (await call(server, "DELETE", f"/v1/sessions/{sandbox_id}"))[0] == 200
            assert session.terminations == 2
            assert session.closed == 1
            assert server.open_sessions == 0

    asyncio.run(check())


def test_server_shutdown_is_bounded_shared_and_retryable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class GatedSession(ClosingSession):
        def __init__(self) -> None:
            super().__init__()
            self.started = asyncio.Event()
            self.release = asyncio.Event()

        @override
        async def close(self) -> None:
            self.closed += 1
            self.started.set()
            await self.release.wait()

    class GatedBackend(ServedBackend):
        @override
        async def prepare(self, preparation: PreparationRequest, /) -> ClosingSession:
            sandbox_id = preparation.sandbox_id
            session = GatedSession()
            self.sessions[sandbox_id] = session
            return session

    async def check() -> None:
        backend = GatedBackend()
        server = RemoteServer(
            RemoteServerConfiguration(
                backend,
                TokenAuthenticator(TokenAuthenticatorConfiguration({ALICE: "alice"})),
                journal=tmp_path / "shutdown.sqlite3",
                termination=TerminationPolicy(cleanup_deadline=0.1),
            )
        )
        await server.start()
        _, created = await call(server, "POST", "/v1/sessions", policy_body(), headers=key())
        session = backend.sessions[created["session"]]
        assert isinstance(session, GatedSession)
        journal_started = asyncio.Event()
        journal_release = asyncio.Event()
        set_session = server._journal.set_session

        async def hold_journal(
            sandbox_id: str, state: SessionState, detail: str | None = None
        ) -> None:
            if state == "closed":
                journal_started.set()
                await journal_release.wait()
            await set_session(sandbox_id, state, detail)

        monkeypatch.setattr(server._journal, "set_session", hold_journal)
        first = asyncio.create_task(server.close())
        second: asyncio.Task[None] | None = None
        try:
            await asyncio.wait_for(session.started.wait(), _HANG_GUARD)
            second = asyncio.create_task(server.close())
            results = await asyncio.wait_for(
                asyncio.gather(
                    asyncio.shield(first), asyncio.shield(second), return_exceptions=True
                ),
                1,
            )
            assert all(isinstance(result, TerminationVerificationError) for result in results)
            assert session.closed == 1
            assert server.open_sessions == 1
            assert server._journal_owned
            await _assert_journal_owned_by_another_process(tmp_path / "shutdown.sqlite3")
            session_close = server._sessions[created["session"]].closing
            assert session_close is not None
            assert not session_close.done()
            record = await server._journal.session(created["session"])
            assert record is not None
            assert record.state == "cleanup_pending"
            session.release.set()
            await asyncio.wait_for(journal_started.wait(), _HANG_GUARD)
            with pytest.raises(TerminationVerificationError, match="cleanup is still running"):
                await server.close()
            assert server._sessions[created["session"]].closing is session_close
            assert not session_close.done()
            assert session.closed == 1
            assert server.open_sessions == 1
            record = await server._journal.session(created["session"])
            assert record is not None
            assert record.state == "released"
            journal_release.set()
            await asyncio.wait_for(asyncio.shield(session_close), _HANG_GUARD)
        finally:
            session.release.set()
            journal_release.set()
            await asyncio.gather(
                first, *(() if second is None else (second,)), return_exceptions=True
            )
            remaining = server._sessions.get(created["session"])
            if remaining is not None and remaining.closing is not None:
                await asyncio.wait_for(asyncio.shield(remaining.closing), _HANG_GUARD)
            server._termination = TerminationPolicy(cleanup_deadline=5)
            await server.close()
        assert session.closed == 1
        assert server.open_sessions == 0

    asyncio.run(check())


def test_cancelled_server_shutdown_waiter_keeps_journal_ownership(tmp_path: Path) -> None:
    class GatedSession(ClosingSession):
        def __init__(self) -> None:
            super().__init__()
            self.started = asyncio.Event()
            self.release = asyncio.Event()

        @override
        async def close(self) -> None:
            self.closed += 1
            self.started.set()
            await self.release.wait()

    class GatedBackend(ServedBackend):
        @override
        async def prepare(self, preparation: PreparationRequest, /) -> ClosingSession:
            sandbox_id = preparation.sandbox_id
            session = GatedSession()
            self.sessions[sandbox_id] = session
            return session

    async def check() -> None:
        path = tmp_path / "cancelled-shutdown.sqlite3"
        backend = GatedBackend()
        server = RemoteServer(
            RemoteServerConfiguration(
                backend,
                TokenAuthenticator(TokenAuthenticatorConfiguration({ALICE: "alice"})),
                journal=path,
                termination=TerminationPolicy(cleanup_deadline=0.2),
            )
        )
        await server.start()
        _, created = await call(server, "POST", "/v1/sessions", policy_body(), headers=key())
        session = backend.sessions[created["session"]]
        assert isinstance(session, GatedSession)
        closing = asyncio.create_task(server.close())
        try:
            await asyncio.wait_for(session.started.wait(), _HANG_GUARD)
            closing.cancel()
            await _assert_journal_owned_by_another_process(path)
            (outcome,) = await asyncio.gather(closing, return_exceptions=True)
            assert isinstance(outcome, BaseException)
            assert any(isinstance(error, asyncio.CancelledError) for error in exceptions(outcome))
            assert server._journal_owned
            assert server.open_sessions == 1
            session.release.set()
            cleanup = server._sessions[created["session"]].closing
            assert cleanup is not None
            await asyncio.wait_for(asyncio.shield(cleanup), _HANG_GUARD)
            server._termination = TerminationPolicy(cleanup_deadline=5)
            await server.close()
            contender = await _journal_process(path, uuid.uuid4().hex)
            try:
                await _process_command(contender, b"start")
                assert await _process_line(contender) == b"acquired"
                await _process_command(contender, b"close")
                assert await asyncio.wait_for(contender.wait(), _HANG_GUARD) == 0
            finally:
                await _reap_journal_process(contender)
        finally:
            session.release.set()
            await asyncio.gather(closing, return_exceptions=True)
            server._termination = TerminationPolicy(cleanup_deadline=5)
            await server.close()

    asyncio.run(check())


def test_server_shutdown_retains_inflight_preparation_until_closed(tmp_path: Path) -> None:
    class GatedBackend(ServedBackend):
        def __init__(self) -> None:
            super().__init__()
            self.started = asyncio.Event()
            self.release = asyncio.Event()
            self.cancelled = False

        @override
        async def prepare(self, preparation: PreparationRequest, /) -> ClosingSession:
            policy = preparation.policy
            sandbox_id = preparation.sandbox_id
            self.started.set()
            try:
                await self.release.wait()
            except asyncio.CancelledError:
                self.cancelled = True
                await self.release.wait()
            return await super().prepare(PreparationRequest(policy, sandbox_id))

    async def check() -> None:
        backend = GatedBackend()
        server = RemoteServer(
            RemoteServerConfiguration(
                backend,
                TokenAuthenticator(TokenAuthenticatorConfiguration({ALICE: "alice"})),
                journal=tmp_path / "admission.sqlite3",
                termination=TerminationPolicy(cleanup_deadline=0.1),
            )
        )
        await server.start()
        creating = asyncio.create_task(
            call(server, "POST", "/v1/sessions", policy_body(), headers=key())
        )
        await asyncio.wait_for(backend.started.wait(), _HANG_GUARD)
        closing = asyncio.create_task(server.close())
        try:
            with pytest.raises(TerminationVerificationError, match="preparation"):
                await asyncio.wait_for(asyncio.shield(closing), 1)
            assert not backend.cancelled
            assert server.open_sessions == 1
            assert len(server._preparing) == 1
            [sandbox_id] = server._preparing
            record = await server._journal.session(sandbox_id)
            assert record is not None
            assert (record.owner, record.state) == ("alice", "preparing")
            # The short deadline only bounds the first close; the late session's own
            # cleanup must not race it on a slow host.
            server._termination = TerminationPolicy(cleanup_deadline=5)
            backend.release.set()
            assert (await creating)[0] == 409
        finally:
            backend.release.set()
            await asyncio.gather(closing, creating, return_exceptions=True)
            server._termination = TerminationPolicy(cleanup_deadline=5)
            await server.close()
        [session] = backend.sessions.values()
        assert session.closed == 1
        assert server.open_sessions == 0

    asyncio.run(check())


def test_remote_server_can_restart_after_verified_shutdown(tmp_path: Path) -> None:
    async def check() -> None:
        server = RemoteServer(
            RemoteServerConfiguration(
                ServedBackend(),
                TokenAuthenticator(TokenAuthenticatorConfiguration({ALICE: "alice"})),
                journal=tmp_path / "restart.sqlite3",
            )
        )
        await server.start()
        await server.close()
        await server.start()
        runner = server._runner
        url = server.url
        try:
            assert (await call(server, "GET", "/v1/health"))[0] == 200
            await server.close()
            async with aiohttp.ClientSession() as client:
                with pytest.raises(aiohttp.ClientConnectionError):
                    await client.get(url + "/v1/health")
        finally:
            if runner is not None:
                await runner.cleanup()
            await server._journal.close()

    asyncio.run(check())


def test_failed_server_start_releases_journal_ownership(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def check() -> None:
        path = tmp_path / "failed-start.sqlite3"
        server = RemoteServer(
            RemoteServerConfiguration(
                ServedBackend(),
                TokenAuthenticator(TokenAuthenticatorConfiguration({ALICE: "alice"})),
                journal=path,
            )
        )

        async def fail_start(_: _wire.JSON) -> None:
            raise OSError("startup failure")

        monkeypatch.setattr(server._journal, "fail_interrupted_operations", fail_start)
        with pytest.raises(OSError, match="startup failure"):
            await server.start()
        assert not server._journal_owned
        contender = await _journal_process(path, uuid.uuid4().hex)
        try:
            await _process_command(contender, b"start")
            assert await _process_line(contender) == b"acquired"
            await _process_command(contender, b"close")
            assert await asyncio.wait_for(contender.wait(), _HANG_GUARD) == 0
        finally:
            await _reap_journal_process(contender)
            await server.close()

    asyncio.run(check())


def test_server_start_preserves_failure_and_retryable_journal_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def check() -> None:
        server = RemoteServer(
            RemoteServerConfiguration(
                ServedBackend(),
                TokenAuthenticator(TokenAuthenticatorConfiguration({ALICE: "alice"})),
                journal=tmp_path / "startup-journal.sqlite3",
            )
        )
        original_close = server._journal.close
        cleanup_fails = True

        async def fail_start(_: _wire.JSON) -> None:
            raise OSError("startup failure")

        async def close_journal() -> None:
            if cleanup_fails:
                raise OSError("journal cleanup failure")
            await original_close()

        monkeypatch.setattr(server._journal, "fail_interrupted_operations", fail_start)
        monkeypatch.setattr(server._journal, "close", close_journal)
        try:
            with pytest.raises(BaseExceptionGroup) as caught:
                await server.start()
            errors = exceptions(caught.value)
            assert any(str(error) == "startup failure" for error in errors)
            assert any(str(error) == "journal cleanup failure" for error in errors)
            with pytest.raises(SandboxStateError):
                await server.start()
            await _assert_journal_owned_by_another_process(tmp_path / "startup-journal.sqlite3")
            cleanup_fails = False
            await server.close()
            await server._journal.open()
        finally:
            cleanup_fails = False
            await original_close()

    asyncio.run(check())


def test_server_close_waits_for_startup_and_prevents_serving(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def check() -> None:
        server = RemoteServer(
            RemoteServerConfiguration(
                ServedBackend(),
                TokenAuthenticator(TokenAuthenticatorConfiguration({ALICE: "alice"})),
                journal=tmp_path / "startup-barrier.sqlite3",
            )
        )
        entered = asyncio.Event()
        release = asyncio.Event()
        close_entered = asyncio.Event()
        original = server._journal.fail_interrupted_operations

        async def gated_start(response: _wire.JSON) -> None:
            entered.set()
            await release.wait()
            await original(response)

        async def close() -> None:
            close_entered.set()
            await server.close()

        monkeypatch.setattr(server._journal, "fail_interrupted_operations", gated_start)
        starting = asyncio.create_task(server.start())
        closing: asyncio.Task[None] | None = None
        try:
            await asyncio.wait_for(entered.wait(), 2)
            closing = asyncio.create_task(close())
            await asyncio.wait_for(close_entered.wait(), 2)
            assert not closing.done()
            with pytest.raises(SandboxStateError):
                await server.start()
            release.set()
            with pytest.raises(SandboxStateError):
                await starting
            await closing
            with pytest.raises(SandboxStateError):
                _ = server.url
            await server._journal.open()
        finally:
            release.set()
            await asyncio.gather(
                starting, *(() if closing is None else (closing,)), return_exceptions=True
            )
            await server.close()
            await server._journal.close()

    asyncio.run(check())


def test_server_start_retains_failed_listener_setup_for_cleanup_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def check() -> None:
        server = RemoteServer(
            RemoteServerConfiguration(
                ServedBackend(),
                TokenAuthenticator(TokenAuthenticatorConfiguration({ALICE: "alice"})),
                journal=tmp_path / "startup-listener.sqlite3",
            )
        )
        original_cleanup = server_module.web.AppRunner.cleanup
        cleanup_fails = True

        async def fail_setup(_: server_module.web.AppRunner) -> None:
            raise OSError("listener setup failure")

        async def cleanup(runner: server_module.web.AppRunner) -> None:
            if cleanup_fails:
                raise OSError("listener cleanup failure")
            await original_cleanup(runner)

        monkeypatch.setattr(server_module.web.AppRunner, "setup", fail_setup)
        monkeypatch.setattr(server_module.web.AppRunner, "cleanup", cleanup)
        try:
            with pytest.raises(BaseExceptionGroup) as caught:
                await server.start()
            errors = exceptions(caught.value)
            assert any(str(error) == "listener setup failure" for error in errors)
            assert any(str(error) == "listener cleanup failure" for error in errors)
            assert server._runner is not None
            cleanup_fails = False
            await server.close()
            assert server._runner is None
            await server._journal.open()
        finally:
            cleanup_fails = False
            await server.close()
            await server._journal.close()

    asyncio.run(check())


@pytest.mark.parametrize("hold_journal_close", [False, True])
def test_server_startup_shutdown_timeout_retains_ownership(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, hold_journal_close: bool
) -> None:
    async def check() -> None:
        server = RemoteServer(
            RemoteServerConfiguration(
                ServedBackend(),
                TokenAuthenticator(TokenAuthenticatorConfiguration({ALICE: "alice"})),
                journal=tmp_path / "startup-timeout.sqlite3",
                termination=TerminationPolicy(cleanup_deadline=0.1),
            )
        )
        entered = asyncio.Event()
        release = asyncio.Event()
        journal_started = asyncio.Event()
        journal_release = asyncio.Event()
        original = server._journal.fail_interrupted_operations
        original_close = server._journal.close

        async def gated_start(response: _wire.JSON) -> None:
            entered.set()
            await release.wait()
            await original(response)

        async def gated_close() -> None:
            if hold_journal_close:
                journal_started.set()
                await journal_release.wait()
            await original_close()

        monkeypatch.setattr(server._journal, "fail_interrupted_operations", gated_start)
        monkeypatch.setattr(server._journal, "close", gated_close)
        starting = asyncio.create_task(server.start())
        try:
            await asyncio.wait_for(entered.wait(), 2)
            with pytest.raises(TerminationVerificationError, match="startup"):
                await server.close()
            assert not starting.done()
            with pytest.raises(SandboxStateError):
                await server.start()
            server._termination = TerminationPolicy(
                cleanup_deadline=1.0 if hold_journal_close else 5.0
            )
            release.set()
            if hold_journal_close:
                await asyncio.wait_for(journal_started.wait(), _HANG_GUARD)
            with pytest.raises((SandboxStateError, BaseExceptionGroup)) as caught:
                await starting
            errors = exceptions(caught.value)
            assert len(errors) == (2 if hold_journal_close else 1)
            assert isinstance(errors[0], SandboxStateError)
            assert str(errors[0]) == "the remote server is closing"
            if hold_journal_close:
                assert isinstance(errors[1], TerminationVerificationError)
                assert str(errors[1]) == "remote journal cleanup is still running"
                assert server._journal_owned
                assert server._journal_cleanup is not None
                assert not server._journal_cleanup.done()
            journal_release.set()
            if server._journal_cleanup is not None:
                await asyncio.wait_for(asyncio.shield(server._journal_cleanup), _HANG_GUARD)
            server._termination = TerminationPolicy(cleanup_deadline=5)
            await server.close()
            assert not server._journal_owned
            await server._journal.open()
        finally:
            release.set()
            journal_release.set()
            await asyncio.gather(starting, return_exceptions=True)
            if server._journal_cleanup is not None:
                await asyncio.wait_for(asyncio.shield(server._journal_cleanup), _HANG_GUARD)
            server._termination = TerminationPolicy(cleanup_deadline=5)
            await server.close()
            await server._journal.close()

    asyncio.run(check())


def test_cancelled_server_start_waits_for_owned_startup_and_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def check() -> None:
        server = RemoteServer(
            RemoteServerConfiguration(
                ServedBackend(),
                TokenAuthenticator(TokenAuthenticatorConfiguration({ALICE: "alice"})),
                journal=tmp_path / "startup-cancel.sqlite3",
            )
        )
        entered = asyncio.Event()
        cancelled = asyncio.Event()
        release = asyncio.Event()

        async def gated_start(_: _wire.JSON) -> None:
            entered.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                cancelled.set()
                await release.wait()
                raise

        monkeypatch.setattr(server._journal, "fail_interrupted_operations", gated_start)
        starting = asyncio.create_task(server.start())
        try:
            await asyncio.wait_for(entered.wait(), 2)
            starting.cancel()
            await asyncio.wait_for(cancelled.wait(), 2)
            assert not starting.done()
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await starting
            await server._journal.open()
        finally:
            release.set()
            await asyncio.gather(starting, return_exceptions=True)
            await server.close()
            await server._journal.close()

    asyncio.run(check())


def test_remote_close_waits_for_upload_and_staging_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def check() -> None:
        receiving = asyncio.Event()
        finish_upload = asyncio.Event()
        cleaning = asyncio.Event()
        finish_cleanup = asyncio.Event()
        original_receive = RemoteServer._receive_checkpoint

        async def receive(self: RemoteServer, *args: Any, **kwargs: Any) -> None:
            receiving.set()
            await original_receive(self, *args, **kwargs)

        async def make_stage(_: Path | None, *, owned_staging: set[Path] | None = None) -> Path:
            return await artifact_module.stage(tmp_path, owned_staging=owned_staging)

        async def remove_stage(path: Path) -> None:
            cleaning.set()
            await finish_cleanup.wait()
            await artifact_module.unstage(path)

        monkeypatch.setattr(RemoteServer, "_receive_checkpoint", receive)
        monkeypatch.setattr(server_module, "stage", make_stage)
        monkeypatch.setattr(server_module, "unstage", remove_stage)
        payload = b"checkpoint:owned"

        async def chunks() -> AsyncGenerator[bytes]:
            yield payload[:4]
            await finish_upload.wait()
            yield payload[4:]

        async with serving(tmp_path) as server, aiohttp.ClientSession() as http:
            _, created = await call(server, "POST", "/v1/sessions", policy_body(), headers=key())
            session_id = created["session"]
            execution_id = uuid.uuid4().hex

            async def upload() -> int | None:
                try:
                    async with http.post(
                        server.url + f"/v1/sessions/{session_id}/restores/{execution_id}",
                        data=chunks(),
                        headers={
                            "Authorization": f"Bearer {ALICE}",
                            "Content-Length": str(len(payload)),
                            _wire.DIGEST_HEADER: hashlib.sha256(payload).hexdigest(),
                        },
                    ) as response:
                        await response.read()
                        return response.status
                except aiohttp.ClientConnectionError:
                    # The server may close the rejected upload before the client reads the 409.
                    return None

            uploading = asyncio.create_task(upload())
            await asyncio.wait_for(receiving.wait(), 2)
            deleting = asyncio.create_task(call(server, "DELETE", f"/v1/sessions/{session_id}"))
            try:
                with pytest.raises(TimeoutError):
                    await asyncio.wait_for(asyncio.shield(deleting), 0.1)
                finish_upload.set()
                await asyncio.wait_for(cleaning.wait(), 2)
                with pytest.raises(TimeoutError):
                    await asyncio.wait_for(asyncio.shield(deleting), 0.1)
                finish_cleanup.set()
                assert (await deleting)[0] == 200
                assert await uploading in (409, None)
            finally:
                finish_upload.set()
                finish_cleanup.set()
                await asyncio.gather(deleting, uploading, return_exceptions=True)

    asyncio.run(check())


def test_remote_close_waits_for_checkpoint_and_staging_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class GatedSession(ClosingSession):
        def __init__(self) -> None:
            super().__init__()
            self.started_checkpoint = asyncio.Event()
            self.finish_checkpoint = asyncio.Event()

        @override
        async def checkpoint(self, checkpoint: BoundaryCheckpointRequest, /) -> None:
            destination = checkpoint.destination
            self.started_checkpoint.set()
            await self.finish_checkpoint.wait()
            await asyncio.to_thread(destination.write_bytes, b"checkpoint")

    class GatedBackend(ServedBackend):
        @override
        async def prepare(self, preparation: PreparationRequest, /) -> ClosingSession:
            sandbox_id = preparation.sandbox_id
            session = GatedSession()
            self.sessions[sandbox_id] = session
            return session

    async def check() -> None:
        backend = GatedBackend()
        cleaning = asyncio.Event()
        finish_cleanup = asyncio.Event()

        async def make_stage(_: Path | None, *, owned_staging: set[Path] | None = None) -> Path:
            return await artifact_module.stage(tmp_path, owned_staging=owned_staging)

        async def remove_stage(path: Path) -> None:
            cleaning.set()
            await finish_cleanup.wait()
            await artifact_module.unstage(path)

        monkeypatch.setattr(server_module, "stage", make_stage)
        monkeypatch.setattr(server_module, "unstage", remove_stage)
        async with serving(tmp_path, backend) as server:
            _, created = await call(server, "POST", "/v1/sessions", policy_body(), headers=key())
            session_id = created["session"]
            execution_id = uuid.uuid4().hex
            base = f"/v1/sessions/{session_id}/executions"
            status, _ = await call(
                server,
                "POST",
                base,
                {
                    "execution": execution_id,
                    "request": _wire.encode_request(request("import time; time.sleep(30)")),
                },
            )
            assert status == 200
            assert (await call(server, "POST", f"{base}/{execution_id}/start", {}))[0] == 200
            session = backend.sessions[session_id]
            assert isinstance(session, GatedSession)

            async def checkpoint() -> int:
                async with (
                    aiohttp.ClientSession() as http,
                    http.post(
                        server.url + f"{base}/{execution_id}/checkpoint",
                        json={"leave_running": True},
                        headers={"Authorization": f"Bearer {ALICE}"},
                    ) as response,
                ):
                    await response.read()
                    return response.status

            transfer = asyncio.create_task(checkpoint())
            await asyncio.wait_for(session.started_checkpoint.wait(), 2)
            deleting = asyncio.create_task(call(server, "DELETE", f"/v1/sessions/{session_id}"))
            try:
                with pytest.raises(TimeoutError):
                    await asyncio.wait_for(asyncio.shield(deleting), 0.1)
                session.finish_checkpoint.set()
                await asyncio.wait_for(cleaning.wait(), 2)
                with pytest.raises(TimeoutError):
                    await asyncio.wait_for(asyncio.shield(deleting), 0.1)
                finish_cleanup.set()
                assert await transfer == 200
                assert (await deleting)[0] == 200
            finally:
                session.finish_checkpoint.set()
                finish_cleanup.set()
                await asyncio.gather(deleting, transfer, return_exceptions=True)

    asyncio.run(check())


def test_remote_checkpoint_cleanup_failure_is_not_a_complete_transfer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class CheckpointSession(ClosingSession):
        @override
        async def checkpoint(self, checkpoint: BoundaryCheckpointRequest, /) -> None:
            destination = checkpoint.destination
            await asyncio.to_thread(destination.write_bytes, b"checkpoint")

    class CheckpointBackend(ServedBackend):
        @override
        async def prepare(self, preparation: PreparationRequest, /) -> ClosingSession:
            sandbox_id = preparation.sandbox_id
            session = CheckpointSession()
            self.sessions[sandbox_id] = session
            return session

    async def check() -> None:
        backend = CheckpointBackend()
        failing = True

        async def make_stage(_: Path | None, *, owned_staging: set[Path] | None = None) -> Path:
            return await artifact_module.stage(tmp_path, owned_staging=owned_staging)

        async def unstage(path: Path) -> None:
            if failing:
                raise OSError("injected checkpoint staging cleanup failure")
            await artifact_module.unstage(path)

        monkeypatch.setattr(server_module, "stage", make_stage)
        monkeypatch.setattr(server_module, "unstage", unstage)
        async with serving(tmp_path, backend) as server:
            _, created = await call(server, "POST", "/v1/sessions", policy_body(), headers=key())
            session_id = created["session"]
            execution_id = uuid.uuid4().hex
            base = f"/v1/sessions/{session_id}/executions"
            status, _ = await call(
                server,
                "POST",
                base,
                {
                    "execution": execution_id,
                    "request": _wire.encode_request(request("import time; time.sleep(30)")),
                },
            )
            assert status == 200
            assert (await call(server, "POST", f"{base}/{execution_id}/start", {}))[0] == 200
            try:
                async with (
                    aiohttp.ClientSession() as http,
                    http.post(
                        server.url + f"{base}/{execution_id}/checkpoint",
                        json={"leave_running": True},
                        headers={"Authorization": f"Bearer {ALICE}"},
                    ) as response,
                ):
                    with pytest.raises(aiohttp.ClientPayloadError):
                        await response.read()
                assert (await call(server, "DELETE", f"/v1/sessions/{session_id}"))[0] >= 500
                assert backend.sessions[session_id].closed == 0
            finally:
                failing = False
            assert (await call(server, "DELETE", f"/v1/sessions/{session_id}"))[0] == 200
            assert backend.sessions[session_id].closed == 1
            assert not await asyncio.to_thread(lambda: tuple(tmp_path.glob("isolattice-*")))

    asyncio.run(check())


def test_remote_client_retries_transient_session_release(tmp_path: Path) -> None:
    class FlakySession(ClosingSession):
        fail = True

        @override
        async def close(self) -> None:
            self.closed += 1
            if self.fail:
                raise SandboxBackendError("injected session cleanup failure")

    class FlakyBackend(ServedBackend):
        @override
        async def prepare(self, preparation: PreparationRequest, /) -> ClosingSession:
            sandbox_id = preparation.sandbox_id
            session = FlakySession()
            self.sessions[sandbox_id] = session
            return session

    async def check() -> None:
        backend = FlakyBackend()
        async with serving(tmp_path, backend) as server:
            sandbox = Sandbox(
                SandboxConfiguration(
                    backend=RemoteBackend(
                        RemoteBackendConfiguration([RemoteEndpoint(server.url, ALICE)])
                    )
                )
            )
            instance = await sandbox.create(
                SandboxCreateRequest(policy=SandboxPolicy(termination=QUICK))
            )
            [session] = backend.sessions.values()
            assert isinstance(session, FlakySession)
            try:
                with pytest.raises(BaseExceptionGroup, match="cleanup failed"):
                    await instance.close()
                assert session.closed == 1
            finally:
                session.fail = False
            await instance.close()
            await sandbox.close()
            assert session.closed == 2
            assert server.open_sessions == 0

    asyncio.run(check())


def test_unknown_remote_acceptance_can_be_reconciled_without_replaying_work(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = _Api.retry
    dropped = False

    async def drop_response(self: _Api, *args: Any, **kwargs: Any) -> Any:
        nonlocal dropped
        response = await original(self, *args, **kwargs)
        if args[:2] == ("POST", "/v1/sessions") and not dropped:
            dropped = True
            raise _TransportError("injected lost acceptance response")
        return response

    monkeypatch.setattr(_Api, "retry", drop_response)

    async def check() -> None:
        backend = ServedBackend()
        async with serving(tmp_path, backend) as server:
            controller = QuotaResourceController(QuotaConfiguration(max_instances=1))
            remote = RemoteBackend(RemoteBackendConfiguration([RemoteEndpoint(server.url, ALICE)]))
            sandbox = Sandbox(SandboxConfiguration(backend=remote, resource_controller=controller))
            with pytest.raises(TerminationVerificationError, match="acceptance"):
                await sandbox.create(SandboxCreateRequest(policy=SandboxPolicy(termination=QUICK)))
            assert server.open_sessions == 1
            assert controller.usage(QuotaUsageRequest("default"))[0] == 1
            await sandbox.close()
            assert server.open_sessions == 0
            assert controller.usage(QuotaUsageRequest("default"))[0] == 0
            [session] = backend.sessions.values()
            assert session.closed == 1
            assert len(backend.sessions) == 1

    asyncio.run(check())


def test_remote_failed_preparation_retains_session_until_owner_reconciles(tmp_path: Path) -> None:
    class FlakySession(ClosingSession):
        fail = True

        @override
        async def close(self) -> None:
            self.closed += 1
            if self.fail:
                raise SandboxBackendError("injected cleanup failure")

    class FailedPreparation(ServedBackend):
        @override
        async def prepare(self, preparation: PreparationRequest, /) -> ClosingSession:
            sandbox_id = preparation.sandbox_id
            session = FlakySession()
            self.sessions[sandbox_id] = session
            try:
                await session.close()
            except SandboxBackendError as cleanup:
                raise ExceptionGroup(
                    "preparation and cleanup failed",
                    [
                        RuntimeError("injected allocation failure"),
                        BackendPreparationError(session, cleanup),
                    ],
                ) from None
            raise AssertionError("initial cleanup should fail")

    async def check() -> None:
        backend = FailedPreparation()
        async with serving(tmp_path, backend) as server:
            controller = QuotaResourceController(QuotaConfiguration(max_instances=1))
            sandbox = Sandbox(
                SandboxConfiguration(
                    backend=RemoteBackend(
                        RemoteBackendConfiguration([RemoteEndpoint(server.url, ALICE)])
                    ),
                    resource_controller=controller,
                )
            )
            with pytest.raises(TerminationVerificationError, match="acceptance"):
                await sandbox.create(SandboxCreateRequest(policy=SandboxPolicy(termination=QUICK)))
            [session_id] = backend.sessions
            session = backend.sessions[session_id]
            assert isinstance(session, FlakySession)
            assert session_id in server.unreconciled
            assert controller.usage(QuotaUsageRequest("default"))[0] == 1
            session.fail = False
            await sandbox.close()
            assert session.closed == 2
            assert server.open_sessions == 0
            assert controller.usage(QuotaUsageRequest("default"))[0] == 0

    asyncio.run(check())


def test_remote_execution_retries_unverified_termination(tmp_path: Path) -> None:
    class FlakySession(ClosingSession):
        @override
        async def terminate(self, termination: BoundaryTerminationRequest, /) -> TerminationReport:
            boundary = termination.boundary
            policy = termination.policy
            force_requested = termination.force_requested
            if self.terminations == 0:
                self.terminations += 1
                return TerminationReport(boundary.boundary_id, 1, 1, "unknown", False)
            return await super().terminate(
                BoundaryTerminationRequest(boundary, policy, force_requested)
            )

    class FlakyBackend(ServedBackend):
        @override
        async def prepare(self, preparation: PreparationRequest, /) -> ClosingSession:
            sandbox_id = preparation.sandbox_id
            session = FlakySession()
            self.sessions[sandbox_id] = session
            return session

    async def check() -> None:
        backend = FlakyBackend()
        async with serving(tmp_path, backend) as server:
            _, created = await call(server, "POST", "/v1/sessions", policy_body(), headers=key())
            session_id = created["session"]
            execution_id = uuid.uuid4().hex
            base = f"/v1/sessions/{session_id}/executions"
            status, _ = await call(
                server,
                "POST",
                base,
                {"execution": execution_id, "request": _wire.encode_request(request("pass"))},
            )
            assert status == 200
            path = f"{base}/{execution_id}/terminate"
            body = {"policy": _wire.encode_termination_policy(QUICK)}
            status, failure = await call(server, "POST", path, body)
            assert status >= 500
            assert failure["error"]["type"] == "verification"
            status, result = await call(server, "POST", path, body)
            assert status == 200
            report = _wire.decode_report(result)
            assert report.boundary_id == f"{session_id}/{execution_id}"
            assert report.state == "terminated"
            assert report.resources_released
            assert backend.sessions[session_id].terminations == 2
            assert (await call(server, "DELETE", f"/v1/sessions/{session_id}"))[0] == 200

    asyncio.run(check())


def test_remote_unknown_boundary_allocation_never_reports_release(tmp_path: Path) -> None:
    async def check() -> None:
        backend = ServedBackend()
        async with serving(tmp_path, backend) as server:
            _, created = await call(server, "POST", "/v1/sessions", policy_body(), headers=key())
            session_id = created["session"]
            backend.sessions[session_id].fail_creation_unknown = True
            execution_id = uuid.uuid4().hex
            base = f"/v1/sessions/{session_id}/executions"
            status, _ = await call(
                server,
                "POST",
                base,
                {"execution": execution_id, "request": _wire.encode_request(request("pass"))},
            )
            assert status >= 500
            try:
                status, result = await call(
                    server,
                    "POST",
                    f"{base}/{execution_id}/terminate",
                    {"policy": _wire.encode_termination_policy(QUICK)},
                )
                assert status >= 500
                assert result["error"]["type"] == "verification"
                assert (await call(server, "DELETE", f"/v1/sessions/{session_id}"))[0] >= 500
                assert server.open_sessions == 1
            finally:
                # This fake allocated no resource; retire its simulated unknown outcome.
                execution = server._sessions[session_id].executions[execution_id]
                execution.created = None
            assert (await call(server, "DELETE", f"/v1/sessions/{session_id}"))[0] == 200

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
                RemoteBackendConfiguration(
                    [RemoteEndpoint(full.url, ALICE), RemoteEndpoint(strict.url, ALICE)]
                )
            )
            async with (
                Sandbox(SandboxConfiguration(backend=remote)) as sandbox,
                await sandbox.create(
                    SandboxCreateRequest(policy=SandboxPolicy(termination=QUICK))
                ) as instance,
            ):
                result = await instance.run(request("print('placed')"))
                assert result.stdout.strip() == b"placed"
            assert len(spare.sessions) == 1
            with pytest.raises(
                SandboxCapabilityError, match="remote capability requirements were not satisfied"
            ) as denied:
                async with Sandbox(
                    SandboxConfiguration(
                        backend=RemoteBackend(
                            RemoteBackendConfiguration([RemoteEndpoint(strict.url, ALICE)])
                        )
                    )
                ) as sandbox:
                    await sandbox.create(
                        SandboxCreateRequest(policy=SandboxPolicy(network=NetworkAccess.ENABLED))
                    )
            assert "network-less" not in str(denied.value)
            with pytest.raises(SandboxCapabilityError, match="snapshots"):
                await RemoteBackend(
                    RemoteBackendConfiguration([RemoteEndpoint(strict.url, ALICE)])
                ).prepare(
                    PreparationRequest(
                        SandboxPolicy(
                            workspace=True, required_capabilities=(Capability.SNAPSHOTS,)
                        ),
                        uuid.uuid4().hex,
                    )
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


def test_expired_lease_releases_the_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def check() -> None:
        backend = ServedBackend()
        async with serving(tmp_path, backend, lease_seconds=3.0) as server:
            _, created = await call(server, "POST", "/v1/sessions", policy_body(), headers=key())
            [session] = backend.sessions.values()
            journal_started = asyncio.Event()
            journal_release = asyncio.Event()
            set_session = server._journal.set_session

            async def hold_journal(
                sandbox_id: str, state: SessionState, detail: str | None = None
            ) -> None:
                if state == "closed":
                    journal_started.set()
                    await journal_release.wait()
                await set_session(sandbox_id, state, detail)

            monkeypatch.setattr(server._journal, "set_session", hold_journal)
            try:
                await asyncio.wait_for(journal_started.wait(), _HANG_GUARD)
                assert session.closed == 1
                assert server.open_sessions == 1
                status, _ = await call(
                    server, "POST", f"/v1/sessions/{created['session']}/heartbeat"
                )
                assert status == 409
                closing = server._sessions[created["session"]].closing
                assert closing is not None
            finally:
                journal_release.set()
            await asyncio.wait_for(asyncio.shield(closing), _HANG_GUARD)
            assert session.closed == 1
            assert server.open_sessions == 0
            status, _ = await call(server, "POST", f"/v1/sessions/{created['session']}/heartbeat")
            assert status == 404

    asyncio.run(check())


def test_restart_reconciles_sessions_a_previous_server_left_open(tmp_path: Path) -> None:
    async def check() -> None:
        journal_path = tmp_path / "journal.sqlite3"
        lost, failing = uuid.uuid4().hex, uuid.uuid4().hex

        class Partial(ServedBackend):
            fail = True

            @override
            async def reconcile(
                self, reconciliation: ReconciliationRequest, /
            ) -> tuple[TerminationReport, ...]:
                sandbox_id = reconciliation.sandbox_id
                policy = reconciliation.policy
                if sandbox_id == failing and self.fail:
                    self.reconciled.append(sandbox_id)
                    raise SandboxCapabilityError("cannot find it")
                return await super().reconcile(ReconciliationRequest(sandbox_id, policy))

        journal = Journal(journal_path)
        await journal.open()
        await journal_session(journal, Partial, "x" * 16, "d", lost)
        await journal.set_session(lost, "open")
        await journal_session(journal, Partial, "y" * 16, _wire.digest(policy_body()), failing)
        await journal.close()

        backend = Partial()
        server = RemoteServer(
            RemoteServerConfiguration(
                backend,
                TokenAuthenticator(TokenAuthenticatorConfiguration({ALICE: "alice"})),
                journal=journal_path,
                termination=QUICK,
            )
        )
        await server.start()
        try:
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
            with pytest.raises(TerminationVerificationError, match="remain unreconciled"):
                await server.close()
            remaining = {
                record.sandbox_id for record in await server._journal.unfinished_sessions()
            }
            assert remaining == {failing}
        finally:
            backend.fail = False
            await server.close()
        journal = Journal(journal_path)
        await journal.open()
        try:
            remaining = {record.sandbox_id for record in await journal.unfinished_sessions()}
            assert remaining == set()
        finally:
            await journal.close()

    asyncio.run(check())


def test_restart_isolates_stalled_reconciliation_and_retains_capacity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def check() -> None:
        journal_path = tmp_path / "pending-recovery.sqlite3"
        stalled, independent = uuid.uuid4().hex, uuid.uuid4().hex

        class GatedRecovery(ServedBackend):
            def __init__(self) -> None:
                super().__init__()
                self.entered = asyncio.Event()
                self.release = asyncio.Event()
                self.independent = asyncio.Event()

            @override
            async def reconcile(
                self, reconciliation: ReconciliationRequest, /
            ) -> tuple[TerminationReport, ...]:
                sandbox_id = reconciliation.sandbox_id
                self.reconciled.append(sandbox_id)
                if sandbox_id == stalled:
                    self.entered.set()
                    await self.release.wait()
                else:
                    self.independent.set()
                return ()

        journal = Journal(journal_path)
        await journal.open()
        await journal_session(journal, GatedRecovery, "x" * 16, "d", stalled)
        await journal.set_session(stalled, "cleanup_pending")
        await journal_session(journal, GatedRecovery, "y" * 16, "d", independent)
        await journal.set_session(independent, "open")
        await journal.close()
        backend = GatedRecovery()
        server = RemoteServer(
            RemoteServerConfiguration(
                backend,
                TokenAuthenticator(TokenAuthenticatorConfiguration({ALICE: "alice"})),
                journal=journal_path,
                max_sessions=2,
                termination=TerminationPolicy(cleanup_deadline=0.1),
            )
        )
        independent_closed = asyncio.Event()
        set_session = server._journal.set_session

        async def watch_closed(
            sandbox_id: str, state: SessionState, detail: str | None = None
        ) -> None:
            await set_session(sandbox_id, state, detail)
            if sandbox_id == independent and state == "closed":
                independent_closed.set()

        monkeypatch.setattr(server._journal, "set_session", watch_closed)
        starting = asyncio.create_task(server.start())
        try:
            await asyncio.wait_for(backend.entered.wait(), 5)
            await asyncio.wait_for(backend.independent.wait(), 5)
            await asyncio.wait_for(independent_closed.wait(), 5)
            await asyncio.wait_for(asyncio.shield(starting), _HANG_GUARD)
            stalled_task = server._reconciliations[stalled]
            assert not stalled_task.done()
            assert backend.reconciled.count(stalled) == 1
            assert server.open_sessions == 1
            assert stalled in server.unreconciled
            record = await server._journal.session(stalled)
            assert record is not None
            assert record.state == "cleanup_pending"
            record = await server._journal.session(independent)
            assert record is not None
            assert record.state == "closed"
            status, health = await call(server, "GET", "/v1/health")
            assert status == 200
            assert health["sessions"] == 1
            assert health["unreconciled"] == 1
            status, created = await call(
                server, "POST", "/v1/sessions", policy_body(), headers=key()
            )
            assert status == 200
            status, body = await call(server, "POST", "/v1/sessions", policy_body(), headers=key())
            assert (status, body["error"]["type"]) == (503, "capacity")
            server._termination = TerminationPolicy(cleanup_deadline=2)
            with pytest.raises(TerminationVerificationError, match="reconcil"):
                await asyncio.wait_for(server.close(), 5)
            assert backend.sessions[created["session"]].closed == 1
            assert server.open_sessions == 1
            assert server._journal_owned
            assert server._reconciliations[stalled] is stalled_task
            assert not stalled_task.done()
            assert backend.reconciled.count(stalled) == 1
            record = await server._journal.session(stalled)
            assert record is not None
            assert record.state == "cleanup_pending"
            backend.release.set()
            await asyncio.wait_for(asyncio.shield(stalled_task), _HANG_GUARD)
            server._termination = TerminationPolicy(cleanup_deadline=5)
            await server.close()
            assert backend.reconciled.count(stalled) == 1
            assert not server.unreconciled
            assert not server._journal_owned
        finally:
            backend.release.set()
            await asyncio.gather(starting, return_exceptions=True)
            server._termination = TerminationPolicy(cleanup_deadline=5)
            await server.close()

    asyncio.run(check())


def test_restart_reconciliation_respects_the_configured_concurrency_limit(tmp_path: Path) -> None:
    async def check() -> None:
        journal_path = tmp_path / "recovery-capacity.sqlite3"
        identifiers = [uuid.uuid4().hex for _ in range(3)]

        class LimitedRecovery(ServedBackend):
            def __init__(self) -> None:
                super().__init__()
                self.entered = [asyncio.Event() for _ in identifiers]
                self.release = [asyncio.Event() for _ in identifiers]
                self.active = 0
                self.peak = 0

            @override
            async def reconcile(
                self, reconciliation: ReconciliationRequest, /
            ) -> tuple[TerminationReport, ...]:
                sandbox_id = reconciliation.sandbox_id
                index = identifiers.index(sandbox_id)
                self.reconciled.append(sandbox_id)
                self.active += 1
                self.peak = max(self.peak, self.active)
                self.entered[index].set()
                try:
                    await self.release[index].wait()
                    return ()
                finally:
                    self.active -= 1

        journal = Journal(journal_path)
        await journal.open()
        for index, sandbox_id in enumerate(identifiers):
            await journal_session(journal, LimitedRecovery, str(index) * 16, "d", sandbox_id)
        await journal.close()
        backend = LimitedRecovery()
        server = RemoteServer(
            RemoteServerConfiguration(
                backend,
                TokenAuthenticator(TokenAuthenticatorConfiguration({ALICE: "alice"})),
                journal=journal_path,
                max_sessions=2,
                termination=TerminationPolicy(cleanup_deadline=5),
            )
        )
        starting = asyncio.create_task(server.start())
        try:
            await asyncio.wait_for(backend.entered[0].wait(), 2)
            await asyncio.wait_for(backend.entered[1].wait(), 2)
            assert not backend.entered[2].is_set()
            assert len(server._reconciliations) == 2
            assert server.open_sessions == 3
            backend.release[1].set()
            await asyncio.wait_for(backend.entered[2].wait(), 2)
            assert not backend.release[0].is_set()
            assert backend.peak == 2
            assert backend.reconciled.count(identifiers[0]) == 1
            backend.release[2].set()
            backend.release[0].set()
            await asyncio.wait_for(asyncio.shield(starting), _HANG_GUARD)
            assert server.open_sessions == 0
            assert not server.unreconciled
            assert backend.peak == 2
            assert sorted(backend.reconciled) == sorted(identifiers)
        finally:
            for release in backend.release:
                release.set()
            await asyncio.gather(starting, return_exceptions=True)
            await server.close()

    asyncio.run(check())


def test_verified_reconciliation_survives_journal_failure_and_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def check() -> None:
        journal_path = tmp_path / "released-recovery.sqlite3"
        backend = ServedBackend()
        server = RemoteServer(
            RemoteServerConfiguration(
                backend,
                TokenAuthenticator(TokenAuthenticatorConfiguration({ALICE: "alice"})),
                journal=journal_path,
                termination=QUICK,
            )
        )
        await server.start()
        sandbox_id = uuid.uuid4().hex
        await journal_session(server._journal, ServedBackend, "x" * 16, "d", sandbox_id)
        await server._journal.set_session(sandbox_id, "cleanup_pending")
        set_session = server._journal.set_session
        fail_finalization = True

        async def fail_closed(
            sandbox_id: str, state: SessionState, detail: str | None = None
        ) -> None:
            if fail_finalization and state == "closed":
                raise OSError("injected finalization failure")
            await set_session(sandbox_id, state, detail)

        monkeypatch.setattr(server._journal, "set_session", fail_closed)
        try:
            try:
                with pytest.raises(OSError, match="finalization"):
                    await server._start_reconciliation()
                assert backend.reconciled == [sandbox_id]
                assert sandbox_id in server.unreconciled
                record = await server._journal.session(sandbox_id)
                assert record is not None
                assert record.state == "released"
            finally:
                fail_finalization = False
            await server._start_reconciliation()
            assert backend.reconciled == [sandbox_id]
            assert sandbox_id not in server.unreconciled
        finally:
            fail_finalization = False
            await server.close()

        journal = Journal(journal_path)
        await journal.open()
        restarted_id = uuid.uuid4().hex
        await journal.begin_operation("alice", "y" * 16, "d", restarted_id)
        await journal.set_session(restarted_id, "released")
        await journal.close()
        restarted = RemoteServer(
            RemoteServerConfiguration(
                backend,
                TokenAuthenticator(TokenAuthenticatorConfiguration({ALICE: "alice"})),
                journal=journal_path,
                termination=QUICK,
            )
        )
        async with restarted:
            record = await restarted._journal.session(restarted_id)
            assert record is not None
            assert record.state == "closed"
            assert backend.reconciled == [sandbox_id]

    asyncio.run(check())


@pytest.mark.parametrize("backend_failure", [False, True])
def test_reconciliation_retains_journal_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, backend_failure: bool
) -> None:
    async def check() -> None:
        backend = ServedBackend()
        async with serving(tmp_path, backend) as server:
            sandbox_id = uuid.uuid4().hex
            await journal_session(server._journal, ServedBackend, "x" * 16, "d", sandbox_id)
            await server._journal.set_session(sandbox_id, "open")
            if backend_failure:
                backend.reconcile_error = SandboxBackendError("sensitive reconciliation detail")
            set_session = server._journal.set_session
            journal_fails = True

            async def fail_journal(
                sandbox_id: str, state: SessionState, reason: str | None = None
            ) -> None:
                if journal_fails and state == ("unreconciled" if backend_failure else "closed"):
                    raise OSError("injected journal failure")
                await set_session(sandbox_id, state, reason)

            monkeypatch.setattr(server._journal, "set_session", fail_journal)
            try:
                with pytest.raises((OSError, ExceptionGroup)) as caught:
                    await server._start_reconciliation()
                errors = exceptions(caught.value)
                assert any(isinstance(item, OSError) for item in errors)
                if backend_failure:
                    assert any(isinstance(item, SandboxBackendError) for item in errors)
                assert sandbox_id in server.unreconciled
                assert "sensitive reconciliation detail" not in server.unreconciled[sandbox_id]
            finally:
                journal_fails = False
                backend.reconcile_error = None
            await server._start_reconciliation()
            assert sandbox_id not in server.unreconciled
            record = await server._journal.session(sandbox_id)
            assert record is not None
            assert record.state == "closed"

    asyncio.run(check())


def test_lost_endpoint_reports_unavailable(tmp_path: Path) -> None:
    async def check() -> None:
        async with serving(tmp_path) as server:
            url = server.url
        report = await RemoteBackend(
            RemoteBackendConfiguration([RemoteEndpoint(url, ALICE)], request_timeout=1.0)
        ).discover()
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
                Sandbox(
                    SandboxConfiguration(
                        backend=RemoteBackend(RemoteBackendConfiguration([endpoint]))
                    )
                ) as sandbox,
                await sandbox.create(
                    SandboxCreateRequest(policy=SandboxPolicy(termination=QUICK))
                ) as instance,
            ):
                result = await instance.run(
                    request("import sys; print(sys.stdin.read().upper())", stdin=b"tls")
                )
                assert (result.exit_code, result.stdout.strip()) == (0, b"TLS")
            # Without a client certificate the handshake itself is refused.
            anonymous = RemoteEndpoint(server.url, ALICE, ca_file=files["ca.pem"])
            report = await RemoteBackend(
                RemoteBackendConfiguration([anonymous], request_timeout=5)
            ).discover()
            assert not report.available
            # A server certificate the client does not trust is refused too.
            untrusted = RemoteEndpoint(server.url, ALICE)
            assert not (
                await RemoteBackend(
                    RemoteBackendConfiguration([untrusted], request_timeout=5)
                ).discover()
            ).available

    asyncio.run(check())


def statuses(*loads: tuple[int, float]) -> tuple[EndpointStatus, ...]:
    return tuple(
        EndpointStatus(RemoteEndpoint(f"http://127.0.0.1:{9000 + i}", ALICE), i, used, 4, latency)
        for i, (used, latency) in enumerate(loads)
    )


def test_builtin_placement_orders() -> None:
    a, b, c = statuses((1, 0.3), (0, 0.9), (3, 0.1))
    assert list(LeastLoadedPlacement().order(PlacementRequest((a, b, c)))) == [b, a, c]
    assert list(LowestLatencyPlacement().order(PlacementRequest((a, b, c)))) == [c, a, b]
    priority = PriorityPlacement(
        PriorityPlacementConfiguration({c.endpoint.url + "/": 5, a.endpoint.url: 1})
    )
    assert list(priority.order(PlacementRequest((a, b, c)))) == [c, a, b]
    rotation = RoundRobinPlacement()
    firsts = [rotation.order(PlacementRequest((a, b, c)))[0] for _ in range(4)]
    assert firsts == [a, b, c, a]
    # An unhealthy endpoint is skipped and rotation resumes after the last first choice.
    assert rotation.order(PlacementRequest((a, c)))[0] is c
    assert rotation.order(PlacementRequest((a, c)))[0] is a
    assert list(rotation.order(PlacementRequest(()))) == []
    with pytest.raises(TypeError, match="priorities"):
        PriorityPlacement(PriorityPlacementConfiguration({"http://127.0.0.1:1": 1.5}))  # pyrefly: ignore[bad-assignment]


@given(
    st.lists(st.tuples(st.integers(0, 3), st.floats(0, 5, allow_nan=False)), min_size=0, max_size=6)
)
def test_builtin_placements_return_permutations(loads: list[tuple[int, float]]) -> None:
    candidates = statuses(*loads)
    for strategy in (
        LeastLoadedPlacement(),
        LowestLatencyPlacement(),
        PriorityPlacement(PriorityPlacementConfiguration({})),
        RoundRobinPlacement(),
    ):
        for _ in range(3):
            assert sorted(map(id, strategy.order(PlacementRequest(candidates)))) == sorted(
                map(id, candidates)
            )


class DroppingPlacement(PlacementStrategy):
    @override
    def order(self, request: PlacementRequest, /) -> Sequence[EndpointStatus]:
        candidates = request.candidates
        return candidates[1:]


def test_placement_conformance_check() -> None:
    for strategy in (
        LeastLoadedPlacement(),
        LowestLatencyPlacement(),
        PriorityPlacement(PriorityPlacementConfiguration({"http://127.0.0.1:8002": 3})),
        RoundRobinPlacement(),
    ):
        check_placement_strategy(PlacementStrategyCheck(strategy))
    with pytest.raises(ConformanceError):
        check_placement_strategy(PlacementStrategyCheck(DroppingPlacement()))
    with pytest.raises(TypeError):
        check_placement_strategy(PlacementStrategyCheck(object()))


def test_strategies_choose_where_sessions_run(tmp_path: Path) -> None:
    async def place(remote: RemoteBackend) -> None:
        async with (
            Sandbox(SandboxConfiguration(backend=remote)) as sandbox,
            await sandbox.create(
                SandboxCreateRequest(policy=SandboxPolicy(termination=QUICK))
            ) as instance,
        ):
            result = await instance.run(request("print('placed')"))
            assert result.stdout.strip() == b"placed"

    async def check() -> None:
        first, second = ServedBackend(), ServedBackend()
        async with serving(tmp_path, first) as one, serving(tmp_path, second) as two:
            endpoints = [RemoteEndpoint(one.url, ALICE), RemoteEndpoint(two.url, ALICE)]
            rotation = RemoteBackend(
                RemoteBackendConfiguration(endpoints, placement=RoundRobinPlacement())
            )
            for _ in range(4):
                await place(rotation)
            assert (len(first.sessions), len(second.sessions)) == (2, 2)
            preferred = RemoteBackend(
                RemoteBackendConfiguration(
                    endpoints,
                    placement=PriorityPlacement(
                        PriorityPlacementConfiguration({two.url: 10, one.url: 1})
                    ),
                )
            )
            for _ in range(2):
                await place(preferred)
            assert (len(first.sessions), len(second.sessions)) == (2, 4)
            await place(
                RemoteBackend(
                    RemoteBackendConfiguration(endpoints, placement=LowestLatencyPlacement())
                )
            )
            assert len(first.sessions) + len(second.sessions) == 7
            with pytest.raises(SandboxBackendError, match="permutation"):
                await RemoteBackend(
                    RemoteBackendConfiguration(endpoints, placement=DroppingPlacement())
                ).prepare(PreparationRequest(SandboxPolicy(termination=QUICK), uuid.uuid4().hex))
            with pytest.raises(TypeError, match="PlacementStrategy"):
                RemoteBackend(RemoteBackendConfiguration(endpoints, placement=object()))  # pyrefly: ignore[bad-argument-type]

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
    async def check_restore_environment(self, request: RestoreEnvironmentRequest, /) -> None:
        recorded = request.recorded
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
    async def prepare(self, preparation: PreparationRequest, /) -> ClosingSession:
        sandbox_id = preparation.sandbox_id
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
                remote = RemoteBackend(
                    RemoteBackendConfiguration([RemoteEndpoint(server.url, ALICE)])
                )
                report = await remote.discover()
                assert report.capabilities[Capability.SNAPSHOTS].state is (
                    CapabilityState.UNSUPPORTED
                )
                del backend
            store = LocalArtifactStore(LocalArtifactStoreConfiguration(artifacts))
            async with (
                Sandbox(
                    SandboxConfiguration(
                        backend=RemoteBackend(
                            RemoteBackendConfiguration([RemoteEndpoint(source.url, ALICE)])
                        ),
                        artifact_store=store,
                        staging_directory=staging,
                    )
                ) as sandbox,
                await sandbox.create(
                    SandboxCreateRequest(policy=SandboxPolicy(termination=QUICK))
                ) as instance,
            ):
                handle = await instance.start(request("import time; time.sleep(30)"))
                [origin] = first.migrating.values()
                await origin.started.wait()
                await handle.started()
                usage = await handle.usage()
                assert usage.memory_bytes == 4096
                manifest = await handle.checkpoint(CheckpointRequest("moved", leave_running=False))
                assert origin.leave_running == [False]
                assert dict(manifest.metadata) == engine
                report = await handle.cancel(CancellationRequest())
                assert report is not None
                assert report.resources_released
            async with (
                Sandbox(
                    SandboxConfiguration(
                        backend=RemoteBackend(
                            RemoteBackendConfiguration([RemoteEndpoint(target.url, ALICE)])
                        ),
                        artifact_store=store,
                        staging_directory=staging,
                    )
                ) as sandbox,
                await sandbox.create(
                    SandboxCreateRequest(policy=SandboxPolicy(termination=QUICK))
                ) as instance,
            ):
                restored = await instance.restore(
                    CheckpointRestoreRequest("moved", keep_connections=True)
                )
                [destination] = second.migrating.values()
                await destination.restored_event.wait()
                assert destination.kept_connections == [True]
                assert destination.checked == [engine]
                assert destination.restored[0].startswith(b"checkpoint:")
                await destination.started.wait()
                await restored.cancel(CancellationRequest(force=True))
            assert list(staging.iterdir()) == []

    asyncio.run(check())


def test_incompatible_checkpoint_environment_is_refused_remotely(tmp_path: Path) -> None:
    store = LocalArtifactStore(LocalArtifactStoreConfiguration(tmp_path / "store"))
    (tmp_path / "store").mkdir()

    async def check() -> None:
        first = MigratingBackend(tmp_path, {"engine": "old"})
        second = MigratingBackend(tmp_path, {"engine": "new"})
        async with serving(tmp_path, first) as source, serving(tmp_path, second) as target:
            async with (
                Sandbox(
                    SandboxConfiguration(
                        backend=RemoteBackend(
                            RemoteBackendConfiguration([RemoteEndpoint(source.url, ALICE)])
                        ),
                        artifact_store=store,
                    )
                ) as sandbox,
                await sandbox.create(
                    SandboxCreateRequest(policy=SandboxPolicy(termination=QUICK))
                ) as instance,
            ):
                handle = await instance.start(request("import time; time.sleep(30)"))
                [origin] = first.migrating.values()
                await origin.started.wait()
                await handle.started()
                await handle.checkpoint(CheckpointRequest("old"))
                await handle.cancel(CancellationRequest(force=True))
            async with (
                Sandbox(
                    SandboxConfiguration(
                        backend=RemoteBackend(
                            RemoteBackendConfiguration([RemoteEndpoint(target.url, ALICE)])
                        ),
                        artifact_store=store,
                    )
                ) as sandbox,
                await sandbox.create(
                    SandboxCreateRequest(policy=SandboxPolicy(termination=QUICK))
                ) as instance,
            ):
                with pytest.raises(
                    SandboxArtifactError, match="remote artifact operation failed"
                ) as denied:
                    await instance.restore(CheckpointRestoreRequest("old"))
                assert "incompatible engine" not in str(denied.value)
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


@pytest.mark.parametrize("fails_once", [False, True])
def test_server_owns_cleanup_after_an_attach_client_disconnects(
    tmp_path: Path, fails_once: bool
) -> None:
    async def check() -> None:
        backend = ServedBackend()
        async with serving(tmp_path, backend) as server:
            status, created = await call(
                server, "POST", "/v1/sessions", policy_body(), headers=key()
            )
            assert status == 200
            sandbox_id = created["session"]
            session = backend.sessions[sandbox_id]
            session.fail_termination = fails_once
            try:
                execution_id = uuid.uuid4().hex
                base = f"/v1/sessions/{sandbox_id}/executions"
                body = {
                    "execution": execution_id,
                    "request": _wire.encode_request(request("import time; time.sleep(60)")),
                }
                assert (await call(server, "POST", base, body))[0] == 200
                status, started = await call(server, "POST", f"{base}/{execution_id}/start")
                assert status == 200
                socket_url = "ws" + server.url.removeprefix("http") + "/v1/attach"
                async with aiohttp.ClientSession() as http:
                    socket = await http.ws_connect(
                        socket_url, headers={_wire.TICKET_HEADER: started["ticket"]}
                    )
                    await socket.close()
                await asyncio.wait_for(session.terminating.wait(), 2)
                execution = server._sessions[sandbox_id].executions[execution_id]
                termination = execution.termination
                assert termination is not None
                if fails_once:
                    with pytest.raises(TerminationVerificationError, match="uncertainty"):
                        await asyncio.wait_for(asyncio.shield(termination), 2)
                else:
                    report = await asyncio.wait_for(asyncio.shield(termination), 2)
                    assert report.resources_released
                assert session.terminations == 1
                assert server.open_sessions == 1
                status, _ = await call(server, "POST", f"/v1/sessions/{sandbox_id}/heartbeat")
                assert status == 200
                status, result = await call(server, "GET", f"{base}/{execution_id}/exit")
                assert (status, result["error"]["type"]) == (502, "backend")
                session.fail_termination = False
                status, result = await call(
                    server,
                    "POST",
                    f"{base}/{execution_id}/terminate",
                    {"policy": _wire.encode_termination_policy(QUICK)},
                )
                assert status == 200
                assert _wire.decode_report(result).resources_released
                assert session.terminations == (2 if fails_once else 1)
            finally:
                session.fail_termination = False

    asyncio.run(check())


@pytest.mark.parametrize("attempt_attach", [False, True])
def test_expired_unclaimed_attach_ticket_starts_owned_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, attempt_attach: bool
) -> None:
    async def check() -> None:
        monkeypatch.setattr(server_module, "_MAINTENANCE_INTERVAL", 0.02)
        backend = ServedBackend()
        async with serving(tmp_path, backend) as server:
            _, created = await call(server, "POST", "/v1/sessions", policy_body(), headers=key())
            sandbox_id = created["session"]
            session = backend.sessions[sandbox_id]
            execution_id = uuid.uuid4().hex
            base = f"/v1/sessions/{sandbox_id}/executions"
            body = {
                "execution": execution_id,
                "request": _wire.encode_request(request("import time; time.sleep(60)")),
            }
            assert (await call(server, "POST", base, body))[0] == 200
            _, started = await call(server, "POST", f"{base}/{execution_id}/start")
            token = started["ticket"]
            ticket = server._tickets[token]
            server._tickets[token] = server_module._Ticket(
                ticket.owner, ticket.sandbox_id, ticket.execution_id, 0
            )
            if attempt_attach:
                socket_url = "ws" + server.url.removeprefix("http") + "/v1/attach"
                async with aiohttp.ClientSession() as http:
                    with pytest.raises(aiohttp.WSServerHandshakeError) as refused:
                        await http.ws_connect(socket_url, headers={_wire.TICKET_HEADER: token})
                assert refused.value.status == 401
            await asyncio.wait_for(session.terminating.wait(), 2)
            execution = server._sessions[sandbox_id].executions[execution_id]
            termination = execution.termination
            assert termination is not None
            report = await asyncio.wait_for(asyncio.shield(termination), 2)
            assert report.resources_released
            assert session.terminations == 1
            assert token not in server._tickets
            assert server.open_sessions == 1
            status, result = await call(server, "GET", f"{base}/{execution_id}/exit")
            assert (status, result["error"]["type"]) == (502, "backend")

    asyncio.run(check())


def test_server_cleans_up_after_a_completed_attach_without_a_client_termination(
    tmp_path: Path,
) -> None:
    async def check() -> None:
        backend = ServedBackend()
        async with serving(tmp_path, backend) as server:
            _, created = await call(server, "POST", "/v1/sessions", policy_body(), headers=key())
            sandbox_id = created["session"]
            session = backend.sessions[sandbox_id]
            execution_id = uuid.uuid4().hex
            base = f"/v1/sessions/{sandbox_id}/executions"
            body = {
                "execution": execution_id,
                "request": _wire.encode_request(request("print('done')")),
            }
            assert (await call(server, "POST", base, body))[0] == 200
            _, started = await call(server, "POST", f"{base}/{execution_id}/start")
            socket_url = "ws" + server.url.removeprefix("http") + "/v1/attach"
            async with (
                aiohttp.ClientSession() as http,
                http.ws_connect(
                    socket_url, headers={_wire.TICKET_HEADER: started["ticket"]}
                ) as socket,
            ):
                frames = [message.data[0] async for message in socket]
            assert frames[-1] == _wire.CHANNEL_EXIT
            await asyncio.wait_for(session.terminating.wait(), 2)
            execution = server._sessions[sandbox_id].executions[execution_id]
            termination = execution.termination
            assert termination is not None
            report = await asyncio.wait_for(asyncio.shield(termination), 2)
            assert report.resources_released
            status, result = await call(server, "GET", f"{base}/{execution_id}/exit")
            assert (status, result["exit_code"]) == (200, 0)
            status, report_body = await call(
                server,
                "POST",
                f"{base}/{execution_id}/terminate",
                {"policy": _wire.encode_termination_policy(QUICK)},
            )
            assert status == 200
            assert _wire.decode_report(report_body).resources_released
            assert session.terminations == 1

    asyncio.run(check())


async def eventually(condition: Callable[[], bool]) -> None:
    async with asyncio.timeout(10):
        while not condition():  # noqa: ASYNC110 - polls test-owned state without an event
            await asyncio.sleep(0.01)


def test_lost_attach_connection_fails_and_still_terminates(tmp_path: Path) -> None:
    async def check() -> None:
        backend = ServedBackend()
        async with serving(tmp_path, backend) as server:
            remote = RemoteBackend(RemoteBackendConfiguration([RemoteEndpoint(server.url, ALICE)]))
            async with (
                Sandbox(SandboxConfiguration(backend=remote)) as sandbox,
                await sandbox.create(
                    SandboxCreateRequest(policy=SandboxPolicy(termination=QUICK))
                ) as instance,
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
            remote = RemoteBackend(
                RemoteBackendConfiguration([RemoteEndpoint(server.url, ALICE)], request_timeout=2.0)
            )
            policy = SandboxPolicy(
                termination=TerminationPolicy(graceful_timeout=0.5, cleanup_deadline=2.0)
            )
            sandbox = Sandbox(SandboxConfiguration(backend=remote))
            instance = await sandbox.create(SandboxCreateRequest(policy=policy))
            handle = await instance.start(request("import time; time.sleep(60)"))
            await handle.started()
            remote_session = instance._session
            assert isinstance(remote_session, _RemoteSession)
            try:
                # The server releases its sessions; the client can no longer verify.
                await server.close()
                with pytest.raises((TerminationVerificationError, SandboxBackendError)) as failed:
                    await handle.cancel(CancellationRequest())
                if isinstance(failed.value, TerminationVerificationError):
                    report = failed.value.report
                    assert report is not None
                    assert report.state == "unknown"
                    assert not report.resources_released
                else:
                    # The attach dropped while the server was still shutting down, so the
                    # client's terminate request joined the server's verified termination.
                    assert "attach connection was lost" in str(failed.value)
                    report = handle._termination
                    assert report is not None
                    assert report.state == "terminated"
                    assert report.resources_released
                # Late cleanup is bounded by the cleanup deadline; waiting makes close()
                # deterministic.
                await eventually(lambda: not instance.pending_late_cleanups)
                with pytest.raises(BaseExceptionGroup) as stopped:
                    await instance.close()
                assert stopped.group_contains(TerminationVerificationError, match="unknown")
                assert any(
                    "could not be reached" in str(error.__cause__)
                    for error in exceptions(stopped.value)
                )
                assert not instance._session_closed
                with pytest.raises(BaseExceptionGroup):
                    await sandbox.close()
                [session] = backend.sessions.values()
                assert session.terminations == 1
            finally:
                # The test deliberately destroys the server, so no recovery can follow.
                await asyncio.gather(*instance._recovery_tasks.values(), return_exceptions=True)
                remote_session._heartbeat.cancel()
                await asyncio.gather(remote_session._heartbeat, return_exceptions=True)
                await remote_session._api.close()

    asyncio.run(check())
