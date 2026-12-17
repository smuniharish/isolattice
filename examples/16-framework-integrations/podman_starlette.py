"""Own a sandbox in a Starlette lifespan and serve fixed, allow-listed Python jobs.

The route accepts only a job name; the code for each job is fixed on the server,
so a request can never supply source code, arguments or environment. A semaphore
bounds concurrent executions and turns overload into ``503`` instead of queueing.
"""

from __future__ import annotations

import argparse
import asyncio
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, TypedDict

from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from isolattice import (
    Backend,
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

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from starlette.requests import Request

JOBS = {
    "primes": (
        "print(sum(1 for n in range(2, 5000) if all(n % d for d in range(2, int(n**0.5) + 1))))"
    ),
    "fibonacci": "a, b = 0, 1\nfor _ in range(90):\n    a, b = b, a + b\nprint(a)",
}


class State(TypedDict):
    instance: SandboxInstance
    slots: asyncio.Semaphore


def create_app(backend: Backend, python: str, *, concurrency: int = 2) -> Starlette:
    """Create an app whose lifespan owns one sandbox instance."""

    @asynccontextmanager
    async def lifespan(_: Starlette) -> AsyncIterator[State]:
        async with (
            Sandbox(SandboxConfiguration(backend=backend)) as sandbox,
            await sandbox.create(
                SandboxCreateRequest(policy=SandboxPolicy(execution_timeout=60))
            ) as instance,
        ):
            yield {"instance": instance, "slots": asyncio.Semaphore(concurrency)}

    async def run_job(request: Request) -> JSONResponse:
        source = JOBS.get(request.path_params["job"])
        if source is None:
            return JSONResponse({"error": "unknown job"}, status_code=404)
        slots: asyncio.Semaphore = request.state.slots
        if slots.locked():
            return JSONResponse({"error": "busy"}, status_code=503)
        async with slots:
            instance: SandboxInstance = request.state.instance
            result = await instance.run(
                ExecutionRequest.python(PythonExecutionRequest(source, interpreter=python))
            )
        if result.exit_code != 0 or not result.termination.resources_released:
            return JSONResponse({"error": "job failed"}, status_code=500)
        return JSONResponse({"output": result.stdout.decode().strip()})

    return Starlette(routes=[Route("/jobs/{job}", run_job, methods=["POST"])], lifespan=lifespan)


def main(connection: str, image: str, python: str) -> None:
    backend = PodmanBackend(PodmanBackendConfiguration(connection=connection, image=image))
    with TestClient(create_app(backend, python)) as client:
        primes = client.post("/jobs/primes")
        fibonacci = client.post("/jobs/fibonacci")
        unknown = client.post("/jobs/rm-rf")
    if primes.status_code != 200 or primes.json() != {"output": "669"}:
        raise RuntimeError(f"primes job failed: {primes.status_code} {primes.text}")
    if fibonacci.status_code != 200 or fibonacci.json() != {"output": "2880067194370816120"}:
        raise RuntimeError(f"fibonacci job failed: {fibonacci.status_code} {fibonacci.text}")
    if unknown.status_code != 404:
        raise RuntimeError("an unknown job was not refused")
    print("Primes below 5000:", primes.json()["output"])
    print("Fibonacci(90):", fibonacci.json()["output"])
    print("Unknown job:", unknown.status_code)
    print("Lifespan cleanup: completed")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--connection", required=True, help="rootless Podman connection name")
    parser.add_argument("--image", required=True, help="local image containing Python")
    parser.add_argument(
        "--python", default="/usr/local/bin/python3", help="absolute interpreter path in the image"
    )
    arguments = parser.parse_args()
    main(arguments.connection, arguments.image, arguments.python)
