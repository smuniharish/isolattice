"""Fail new work over to a standby server when the preferred one goes away.

Two ``RemoteServer`` processes front the same engine here; in production each
runs on its own host. ``PriorityPlacement`` sends sessions to the primary while
it is healthy. When the primary shuts down, it first terminates and verifies its
own sessions, and the next session is placed on the standby because the
primary's health probe fails. Running work is never silently re-executed: a
session lost with its server is reported, and only new sessions move.
"""

from __future__ import annotations

import argparse
import asyncio
import secrets
import tempfile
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
    PriorityPlacement,
    PriorityPlacementConfiguration,
    RemoteBackend,
    RemoteBackendConfiguration,
    RemoteEndpoint,
    RemoteServer,
    RemoteServerConfiguration,
    TokenAuthenticator,
    TokenAuthenticatorConfiguration,
)


async def run_once(sandbox: Sandbox, servers: dict[str, RemoteServer], label: str) -> str:
    async with await sandbox.create(
        SandboxCreateRequest(policy=SandboxPolicy(execution_timeout=60))
    ) as instance:
        placed = [name for name, server in servers.items() if server.open_sessions]
        result = await instance.run(ExecutionRequest(argv=("/bin/echo", label)))
    if not result.termination.resources_released:
        raise RuntimeError("a failover execution was not released")
    return f"{result.stdout.decode().strip()} on {', '.join(placed)}"


async def main(connection: str, image: str) -> None:
    token = secrets.token_urlsafe(32)
    with tempfile.TemporaryDirectory() as directory:
        servers = {
            name: RemoteServer(
                RemoteServerConfiguration(
                    PodmanBackend(PodmanBackendConfiguration(connection=connection, image=image)),
                    TokenAuthenticator(TokenAuthenticatorConfiguration({token: "service"})),
                    journal=Path(directory) / f"{name}.sqlite3",
                )
            )
            for name in ("primary", "standby")
        }
        try:
            for server in servers.values():
                await server.start()
            primary, standby = servers["primary"].url, servers["standby"].url
            backend = RemoteBackend(
                RemoteBackendConfiguration(
                    [RemoteEndpoint(primary, token), RemoteEndpoint(standby, token)],
                    placement=PriorityPlacement(
                        PriorityPlacementConfiguration({primary: 10, standby: 1})
                    ),
                )
            )
            async with Sandbox(SandboxConfiguration(backend=backend)) as sandbox:
                print("Before outage:", await run_once(sandbox, servers, "job-1"))
                await servers["primary"].close()
                print("Primary closed with sessions open:", servers["primary"].open_sessions)
                print("After outage:", await run_once(sandbox, servers, "job-2"))
            print(
                "Unreconciled sessions:",
                sum(len(server.unreconciled) for server in servers.values()),
            )
        finally:
            for server in servers.values():
                await server.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--connection", required=True, help="rootless Podman connection name")
    parser.add_argument("--image", required=True, help="local image containing /bin/echo")
    arguments = parser.parse_args()
    asyncio.run(main(arguments.connection, arguments.image))
