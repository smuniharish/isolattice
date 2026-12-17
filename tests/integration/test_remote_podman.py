"""Opt-in remote execution over a real Podman engine; a skip is not evidence.

The server runs Podman sandboxes; the client reaches it over loopback. The crash
test kills a server process outright and checks that a restarted server finds and
removes the orphaned container using its journaled original identity.
"""

from __future__ import annotations

import pytest

# BSD jobs collect this module with aiohttp from OS packages, which can predate the floor.
pytest.importorskip("aiohttp", minversion="3.14.5")

import asyncio
import os
import sqlite3
import sys
import uuid
from pathlib import Path
from typing import TYPE_CHECKING, Any, override

import aiohttp

from isolattice import (
    CancellationRequest,
    Capability,
    CheckpointRequest,
    CheckpointRestoreRequest,
    ExecutionRequest,
    LocalArtifactStore,
    LocalArtifactStoreConfiguration,
    PodmanBackend,
    PodmanBackendConfiguration,
    Sandbox,
    SandboxConfiguration,
    SandboxCreateRequest,
    SandboxPolicy,
    SandboxTimeoutError,
    TerminationPolicy,
)
from isolattice.remote import (
    RemoteBackend,
    RemoteBackendConfiguration,
    RemoteEndpoint,
    RemoteServer,
    RemoteServerConfiguration,
    TokenAuthenticator,
    TokenAuthenticatorConfiguration,
    _wire,
)

if TYPE_CHECKING:
    from isolattice.backend import BackendSession, RecoverablePreparationRequest

pytestmark = pytest.mark.podman

TOKEN = "remote-podman-" + "t" * 32
TERMINATION = TerminationPolicy(
    graceful_timeout=0.2, force_timeout=4, verification_interval=0.1, retry_delay=0.1
)
SERVER = """
import asyncio, sys
from isolattice import PodmanBackend, PodmanBackendConfiguration, TerminationPolicy
from isolattice.remote import (
    RemoteServer,
    RemoteServerConfiguration,
    TokenAuthenticator,
    TokenAuthenticatorConfiguration,
)

async def main() -> None:
    connection, image, journal, token = sys.argv[1:5]
    server = RemoteServer(
        RemoteServerConfiguration(
            PodmanBackend(PodmanBackendConfiguration(connection=connection, image=image)),
            TokenAuthenticator(TokenAuthenticatorConfiguration({token: "tester"})),
            journal=journal,
            lease_seconds=3600,
        )
    )
    async with server:
        print(server.url, flush=True)
        await asyncio.Event().wait()

asyncio.run(main())
"""


class RecordingPodman(PodmanBackend):
    """Records the server-side sandbox IDs so the test can inspect the engine."""

    def __init__(self, configuration: PodmanBackendConfiguration, /) -> None:
        super().__init__(configuration)
        self.prepared: list[str] = []

    @override
    async def prepare_recoverable(
        self, preparation: RecoverablePreparationRequest, /
    ) -> BackendSession:
        self.prepared.append(preparation.sandbox_id)
        return await super().prepare_recoverable(preparation)


async def owned_containers(connection: str, sandbox_id: str) -> list[str]:
    process = await asyncio.create_subprocess_exec(
        "podman", "--connection", connection, "ps", "--all", "--quiet",
        "--filter", f"label=io.isolattice.sandbox={sandbox_id}",
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )  # fmt: skip
    stdout, stderr = await process.communicate()
    assert process.returncode == 0, stderr
    return stdout.decode().split()


async def call(url: str, method: str, path: str, body: object = None) -> Any:
    async with (
        aiohttp.ClientSession() as http,
        http.request(
            method, url + path, json=body, headers={"Authorization": f"Bearer {TOKEN}"}
        ) as response,
    ):
        payload = await response.json()
        assert response.status == 200, payload
        return payload


def sh(script: str, **options: Any) -> ExecutionRequest:
    return ExecutionRequest(argv=("/bin/sh", "-c", script), **options)


def test_remote_podman_execution_streams_and_releases_containers(
    podman_config: tuple[str, str], tmp_path: Path
) -> None:
    connection, image = podman_config

    async def check() -> None:
        backend = RecordingPodman(PodmanBackendConfiguration(connection=connection, image=image))
        server = RemoteServer(
            RemoteServerConfiguration(
                backend,
                TokenAuthenticator(TokenAuthenticatorConfiguration({TOKEN: "tester"})),
                journal=tmp_path / "journal.sqlite3",
            )
        )
        async with server:
            remote = RemoteBackend(RemoteBackendConfiguration([RemoteEndpoint(server.url, TOKEN)]))
            policy = SandboxPolicy(execution_timeout=60, termination=TERMINATION)
            async with Sandbox(SandboxConfiguration(backend=remote)) as sandbox:
                async with await sandbox.create(SandboxCreateRequest(policy=policy)) as instance:
                    result = await instance.run(
                        sh(
                            'IFS= read -r line; printf "IN=%s\\n" "$line"; '
                            "head -c 300000 /dev/zero | tr '\\0' x; echo err >&2; exit 9",
                            stdin=b"over the wire\n",
                        )
                    )
                    assert result.exit_code == 9
                    assert result.stdout.startswith(b"IN=over the wire\n")
                    assert result.stdout.count(b"x") == 300000
                    assert result.stderr == b"err\n"
                    assert result.termination.resources_released
                    with pytest.raises(SandboxTimeoutError):
                        await instance.run(sh("sleep 600", timeout=2.0))
                    [sandbox_id] = backend.prepared
                assert await owned_containers(connection, sandbox_id) == []
            health = await call(server.url, "GET", "/v1/health")
            assert (health["sessions"], health["unreconciled"]) == (0, 0)

    asyncio.run(check())


def test_lease_expiry_removes_an_abandoned_session(
    podman_config: tuple[str, str], tmp_path: Path
) -> None:
    connection, image = podman_config

    async def check() -> None:
        server = RemoteServer(
            RemoteServerConfiguration(
                PodmanBackend(PodmanBackendConfiguration(connection=connection, image=image)),
                TokenAuthenticator(TokenAuthenticatorConfiguration({TOKEN: "tester"})),
                journal=tmp_path / "journal.sqlite3",
                lease_seconds=3,
                termination=TERMINATION,
            )
        )
        async with server:
            sandbox_id = await abandon_running_session(server.url)
            assert len(await owned_containers(connection, sandbox_id)) == 1
            for _ in range(300):
                if not await owned_containers(connection, sandbox_id):
                    break
                await asyncio.sleep(0.2)
            assert await owned_containers(connection, sandbox_id) == []
            assert server.unreconciled == {}

    asyncio.run(check())


async def abandon_running_session(url: str) -> str:
    """Create a session running ``sleep`` and never heartbeat or close it."""
    async with (
        aiohttp.ClientSession() as http,
        http.post(
            url + "/v1/sessions",
            json={"policy": _wire.encode_policy(SandboxPolicy(termination=TERMINATION))},
            headers={"Authorization": f"Bearer {TOKEN}", "Idempotency-Key": uuid.uuid4().hex},
        ) as response,
    ):
        session = await response.json()
        assert response.status == 200, session
    base = f"/v1/sessions/{session['session']}/executions"
    execution = uuid.uuid4().hex
    await call(
        url,
        "POST",
        base,
        {"execution": execution, "request": _wire.encode_request(sh("sleep 600"))},
    )
    await call(url, "POST", f"{base}/{execution}/start")
    return session["session"]


def test_restarted_server_reconciles_containers_of_a_killed_server(
    podman_config: tuple[str, str], tmp_path: Path
) -> None:
    connection, image = podman_config
    journal = tmp_path / "journal.sqlite3"

    async def check() -> None:
        executable = (
            str(Path(sys.base_prefix) / "python.exe") if sys.platform == "win32" else sys.executable
        )
        process = await asyncio.create_subprocess_exec(
            executable, "-c", SERVER, connection, image, str(journal), TOKEN,
            stdout=asyncio.subprocess.PIPE,
            env={**os.environ, "PYTHONUNBUFFERED": "1", "PYTHONPATH": os.pathsep.join(sys.path)},
        )  # fmt: skip
        try:
            assert process.stdout is not None
            async with asyncio.timeout(60):
                url = (await process.stdout.readline()).decode().strip()
            assert url.startswith("http://127.0.0.1:"), url
            sandbox_id = await abandon_running_session(url)
            assert len(await owned_containers(connection, sandbox_id)) == 1
        finally:
            process.kill()
            await process.wait()
        # The killed server could not clean up, so the container is orphaned.
        assert len(await owned_containers(connection, sandbox_id)) == 1
        server = RemoteServer(
            RemoteServerConfiguration(
                PodmanBackend(PodmanBackendConfiguration(connection=connection, image=image)),
                TokenAuthenticator(TokenAuthenticatorConfiguration({TOKEN: "tester"})),
                journal=journal,
                termination=TERMINATION,
            )
        )
        async with server:
            assert server.unreconciled == {}
            assert await owned_containers(connection, sandbox_id) == []
        reopened = await asyncio.to_thread(_session_states, journal)
        assert reopened[sandbox_id] == "closed"

    asyncio.run(check())


def _session_states(journal: Path) -> dict[str, str]:
    connection = sqlite3.connect(journal)
    try:
        return dict(connection.execute("SELECT id, state FROM sessions").fetchall())
    finally:
        connection.close()


COUNTER = "i=0; while [ $i -lt 40 ]; do echo n$i; i=$((i+1)); sleep 0.2; done; exit 7"


def test_checkpoint_moves_a_running_workload_between_remote_servers(
    podman_checkpoint_config: tuple[str, str], tmp_path: Path
) -> None:
    """Both servers drive one rootful engine, so this is not cross-host evidence."""
    connection, image = podman_checkpoint_config

    async def check() -> None:
        source_backend = RecordingPodman(
            PodmanBackendConfiguration(connection=connection, image=image, allow_rootful=True)
        )
        target_backend = RecordingPodman(
            PodmanBackendConfiguration(connection=connection, image=image, allow_rootful=True)
        )
        store = LocalArtifactStore(LocalArtifactStoreConfiguration(tmp_path))
        policy = SandboxPolicy(
            required_capabilities=(Capability.CHECKPOINTS,),
            execution_timeout=120,
            termination=TERMINATION,
        )
        async with (
            RemoteServer(
                RemoteServerConfiguration(
                    source_backend,
                    TokenAuthenticator(TokenAuthenticatorConfiguration({TOKEN: "tester"})),
                    journal=tmp_path / "source.sqlite3",
                )
            ) as source_server,
            RemoteServer(
                RemoteServerConfiguration(
                    target_backend,
                    TokenAuthenticator(TokenAuthenticatorConfiguration({TOKEN: "tester"})),
                    journal=tmp_path / "target.sqlite3",
                )
            ) as target_server,
        ):
            source = RemoteBackend(
                RemoteBackendConfiguration([RemoteEndpoint(source_server.url, TOKEN)])
            )
            async with (
                Sandbox(SandboxConfiguration(backend=source, artifact_store=store)) as sandbox,
                await sandbox.create(SandboxCreateRequest(policy=policy)) as instance,
            ):
                handle = await instance.start(sh(COUNTER))
                stream = handle.output()
                seen = b""
                async for chunk in stream:
                    seen += chunk.data
                    if b"n5\n" in seen:
                        break
                manifest = await handle.checkpoint(
                    CheckpointRequest("moved.ckpt", leave_running=False)
                )
                assert manifest.backend == "remote"
                async for _ in stream:
                    pass
                with pytest.raises(asyncio.CancelledError):
                    await handle.wait()
                report = await handle.cancel(CancellationRequest())
                assert report is not None
                assert report.resources_released
            [source_id] = source_backend.prepared
            assert await owned_containers(connection, source_id) == []
            target = RemoteBackend(
                RemoteBackendConfiguration([RemoteEndpoint(target_server.url, TOKEN)])
            )
            async with (
                Sandbox(SandboxConfiguration(backend=target, artifact_store=store)) as sandbox,
                await sandbox.create(SandboxCreateRequest(policy=policy)) as instance,
            ):
                resumed = await instance.restore(CheckpointRestoreRequest("moved.ckpt"))
                async for _ in resumed.output():
                    pass
                restored = await resumed.wait()
            [target_id] = target_backend.prepared
            assert await owned_containers(connection, target_id) == []
            for server in (source_server, target_server):
                health = await call(server.url, "GET", "/v1/health")
                assert (health["sessions"], health["unreconciled"]) == (0, 0)
        assert restored.exit_code == 7, restored.stderr
        lines = restored.stdout.decode().split()
        first = int(lines[0][1:])
        assert first >= 6
        assert lines == [f"n{index}" for index in range(first, 40)]

    asyncio.run(check())
