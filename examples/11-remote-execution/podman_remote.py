"""Serve rootless Podman sandboxes over loopback and run them through RemoteBackend.

Two servers share one engine; ``RoundRobinPlacement`` places consecutive sessions
on alternate servers. The servers and the client share this process only to keep
the example self-contained; in production each server runs on its engine host
behind TLS.
"""

from __future__ import annotations

import argparse
import asyncio
import secrets
import tempfile
from contextlib import AsyncExitStack
from pathlib import Path

from isolattice import (
    ExecutionRequest,
    PodmanBackend,
    PodmanBackendConfiguration,
    Sandbox,
    SandboxConfiguration,
    SandboxCreateRequest,
    SandboxPolicy,
)
from isolattice.remote import (
    RemoteBackend,
    RemoteBackendConfiguration,
    RemoteEndpoint,
    RemoteServer,
    RemoteServerConfiguration,
    RoundRobinPlacement,
    TokenAuthenticator,
    TokenAuthenticatorConfiguration,
)


async def main(connection: str, image: str) -> None:
    """Run two commands on remote Podman sandboxes; report placement and cleanup."""
    token = secrets.token_urlsafe(32)
    with tempfile.TemporaryDirectory() as directory:
        servers = [
            RemoteServer(
                RemoteServerConfiguration(
                    PodmanBackend(PodmanBackendConfiguration(connection=connection, image=image)),
                    TokenAuthenticator(TokenAuthenticatorConfiguration({token: "example"})),
                    journal=Path(directory) / f"remote-journal-{index}.sqlite3",
                )
            )
            for index in range(2)
        ]
        async with AsyncExitStack() as stack:
            for server in servers:
                await stack.enter_async_context(server)
            backend = RemoteBackend(
                RemoteBackendConfiguration(
                    [RemoteEndpoint(server.url, token) for server in servers],
                    placement=RoundRobinPlacement(),
                )
            )
            placed: list[int] = []
            async with Sandbox(SandboxConfiguration(backend=backend)) as sandbox:
                for line in ("hello", "again"):
                    async with await sandbox.create(
                        SandboxCreateRequest(policy=SandboxPolicy())
                    ) as instance:
                        placed.extend(
                            index for index, server in enumerate(servers) if server.open_sessions
                        )
                        result = await instance.run(
                            ExecutionRequest(
                                argv=("/bin/sh", "-c", 'IFS= read -r line; echo "remote:$line"'),
                                stdin=f"{line}\n".encode(),
                            )
                        )
                    print(f"Remote output: {result.stdout.decode().strip()}")
                    print(f"Remote exit code: {result.exit_code}")
                    print(f"Termination: {result.termination.state}")
            print(f"Servers used in turn: {placed}")
            unreconciled = sum(len(server.unreconciled) for server in servers)
            print(f"Unreconciled sessions: {unreconciled}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--connection", required=True, help="rootless Podman connection name")
    parser.add_argument("--image", required=True, help="local image containing /bin/sh")
    arguments = parser.parse_args()
    asyncio.run(main(arguments.connection, arguments.image))
