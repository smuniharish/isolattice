"""Serve allow-listed sandbox jobs from a plain asyncio TCP server.

No web framework is involved: ``asyncio.start_server`` handles connections, one
``SandboxInstance`` runs every job, and the server and sandbox are owned by the same
``async with`` block, so leaving it stops accepting connections first and then
verifies and releases every execution. Each client sends one job name per line and
gets one line back; a client that sends nothing is disconnected after a timeout.
"""

from __future__ import annotations

import argparse
import asyncio
import json

from isolattice import (
    ExecutionRequest,
    PodmanBackend,
    PodmanBackendConfiguration,
    PythonExecutionRequest,
    Sandbox,
    SandboxConfiguration,
    SandboxCreateRequest,
    SandboxInstance,
    SandboxPolicy,
)

JOBS = {
    "square": "import sys; print(int(sys.argv[1]) ** 2)",
    "reverse": "import sys; print(sys.argv[1][::-1])",
}
MAX_LINE = 256
IDLE_SECONDS = 10


async def handle_client(
    instance: SandboxInstance,
    python: str,
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
) -> None:
    """Answer one ``<job> <argument>`` line with one JSON line."""
    try:
        async with asyncio.timeout(IDLE_SECONDS):
            line = await reader.readuntil(b"\n")
        name, _, argument = line.decode().strip().partition(" ")
        source = JOBS.get(name)
        if source is None or not argument.isalnum() or len(line) > MAX_LINE:
            reply = {"error": "refused"}
        else:
            result = await instance.run(
                ExecutionRequest.python(
                    PythonExecutionRequest(source, args=(argument,), interpreter=python, timeout=30)
                )
            )
            reply = {
                "output": result.stdout.decode().strip(),
                "released": result.termination.resources_released,
            }
        writer.write(json.dumps(reply).encode() + b"\n")
        await writer.drain()
    except (TimeoutError, asyncio.IncompleteReadError, asyncio.LimitOverrunError):
        pass
    finally:
        writer.close()
        await writer.wait_closed()


async def ask(port: int, line: str) -> dict[str, object]:
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    try:
        writer.write(line.encode() + b"\n")
        await writer.drain()
        return json.loads(await reader.readline())
    finally:
        writer.close()
        await writer.wait_closed()


async def main(connection: str, image: str, python: str) -> None:
    backend = PodmanBackend(PodmanBackendConfiguration(connection=connection, image=image))
    async with (
        Sandbox(SandboxConfiguration(backend=backend)) as sandbox,
        await sandbox.create(
            SandboxCreateRequest(policy=SandboxPolicy(execution_timeout=60))
        ) as instance,
    ):
        server = await asyncio.start_server(
            lambda reader, writer: handle_client(instance, python, reader, writer),
            "127.0.0.1",
            0,
            limit=MAX_LINE,
        )
        async with server:
            port = server.sockets[0].getsockname()[1]
            square, reverse, refused = await asyncio.gather(
                ask(port, "square 12"), ask(port, "reverse isolattice"), ask(port, "rm -rf")
            )
        if square != {"output": "144", "released": True}:
            raise RuntimeError(f"square job failed: {square}")
        if reverse != {"output": "ecittalosi", "released": True}:
            raise RuntimeError(f"reverse job failed: {reverse}")
        if refused != {"error": "refused"}:
            raise RuntimeError("an unknown job was not refused")
        print("Concurrent clients served: 3")
        print("square 12 ->", square["output"])
        print("reverse isolattice ->", reverse["output"])
        print("Unknown job:", refused["error"])
    print("Server closed before sandbox cleanup: True")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--connection", required=True, help="rootless Podman connection name")
    parser.add_argument("--image", required=True, help="local image containing Python")
    parser.add_argument(
        "--python", default="/usr/local/bin/python3", help="absolute interpreter path in the image"
    )
    arguments = parser.parse_args()
    asyncio.run(main(arguments.connection, arguments.image, arguments.python))
