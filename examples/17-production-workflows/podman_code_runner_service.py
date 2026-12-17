"""Run a code-execution service that authenticates callers and admits only safe policies.

A ``RemoteServer`` owns the Podman engine. Every request carries a bearer token,
which ``TokenAuthenticator`` maps to an owner, and a ``RemoteAdmission`` decides
server-side, before any container exists, whether that owner's policy is
acceptable: no network, a read-only root, a memory limit and a short timeout.
A client cannot weaken the policy, and an unknown token is refused outright.
The server and clients share this process only to keep the example
self-contained; in production the server runs on its engine host behind TLS.
"""

from __future__ import annotations

import argparse
import asyncio
import secrets
import tempfile
from pathlib import Path
from typing import override

from isolattice import (
    ExecutionRequest,
    NetworkAccess,
    PodmanBackend,
    PodmanBackendConfiguration,
    Sandbox,
    SandboxBackendError,
    SandboxCapabilityError,
    SandboxConfiguration,
    SandboxCreateRequest,
    SandboxPolicy,
    ShellExecutionRequest,
)
from isolattice.remote import (
    RemoteAdmission,
    RemoteAdmissionRequest,
    RemoteBackend,
    RemoteBackendConfiguration,
    RemoteEndpoint,
    RemoteServer,
    RemoteServerConfiguration,
    TokenAuthenticator,
    TokenAuthenticatorConfiguration,
)

MIB = 1024 * 1024
SAFE = SandboxPolicy(memory_bytes=128 * MIB, process_limit=32, execution_timeout=20)


class UntrustedCodeAdmission(RemoteAdmission):
    """Admit only isolated, bounded policies, and only for known owners."""

    def __init__(self, owners: frozenset[str]) -> None:
        self._owners = owners

    @override
    async def admit(self, request: RemoteAdmissionRequest, /) -> None:
        owner, policy = request.owner, request.policy
        if owner not in self._owners:
            raise SandboxCapabilityError(f"{owner} may not run code")
        if policy.network is not NetworkAccess.NONE or not policy.read_only_root:
            raise SandboxCapabilityError("untrusted code needs no network and a read-only root")
        if policy.memory_bytes is None or policy.memory_bytes > 256 * MIB:
            raise SandboxCapabilityError("untrusted code needs a memory limit of at most 256 MiB")
        if policy.execution_timeout > 30:
            raise SandboxCapabilityError("untrusted code may run for at most 30 seconds")


async def submit(url: str, token: str, policy: SandboxPolicy, code: str) -> str:
    backend = RemoteBackend(RemoteBackendConfiguration([RemoteEndpoint(url, token)]))
    async with (
        Sandbox(SandboxConfiguration(backend=backend)) as sandbox,
        await sandbox.create(SandboxCreateRequest(policy=policy)) as instance,
    ):
        result = await instance.run(
            ExecutionRequest.shell(ShellExecutionRequest(code, interpreter="/bin/sh"))
        )
    if not result.termination.resources_released:
        raise RuntimeError("the remote execution was not released")
    return result.stdout.decode().strip()


async def main(connection: str, image: str) -> None:
    alice, mallory = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
    with tempfile.TemporaryDirectory() as directory:
        server = RemoteServer(
            RemoteServerConfiguration(
                PodmanBackend(PodmanBackendConfiguration(connection=connection, image=image)),
                TokenAuthenticator(
                    TokenAuthenticatorConfiguration({alice: "alice", mallory: "mallory"})
                ),
                journal=Path(directory) / "journal.sqlite3",
                admission=UntrustedCodeAdmission(frozenset({"alice"})),
                max_sessions=4,
            )
        )
        async with server:
            print("alice:", await submit(server.url, alice, SAFE, "echo $((6 * 7))"))
            for label, token, policy in (
                ("alice with network", alice, SandboxPolicy(network=NetworkAccess.ENABLED)),
                ("alice without memory limit", alice, SandboxPolicy(execution_timeout=20)),
                ("mallory", mallory, SAFE),
                ("unknown token", secrets.token_urlsafe(32), SAFE),
            ):
                try:
                    await submit(server.url, token, policy, "echo should-not-run")
                except (SandboxCapabilityError, SandboxBackendError) as error:
                    print(f"{label}: refused ({type(error).__name__})")
                else:
                    raise RuntimeError(f"{label} was admitted")
            print("Open sessions after requests:", server.open_sessions)
            print("Unreconciled sessions:", len(server.unreconciled))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--connection", required=True, help="rootless Podman connection name")
    parser.add_argument("--image", required=True, help="local image containing /bin/sh")
    arguments = parser.parse_args()
    asyncio.run(main(arguments.connection, arguments.image))
