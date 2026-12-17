"""Own a sandbox in a FastAPI lifespan and run a fixed, non-user-controlled command."""

from __future__ import annotations

import argparse
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from isolattice import (
    Backend,
    ExecutionRequest,
    PodmanBackend,
    PodmanBackendConfiguration,
    Sandbox,
    SandboxConfiguration,
    SandboxCreateRequest,
    SandboxInstance,
    SandboxPolicy,
)

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator


def create_app(backend: Backend) -> FastAPI:
    """Create an app that owns one sandbox instance for its ASGI lifespan."""
    instance: SandboxInstance | None = None

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncGenerator[None]:
        nonlocal instance
        async with (
            Sandbox(SandboxConfiguration(backend=backend)) as sandbox,
            await sandbox.create(SandboxCreateRequest(policy=SandboxPolicy())) as owned_instance,
        ):
            instance = owned_instance
            try:
                yield
            finally:
                instance = None

    app = FastAPI(lifespan=lifespan)

    @app.get("/run")
    async def run_fixed_command() -> dict[str, int | str]:
        current = instance
        if current is None:
            raise HTTPException(status_code=503, detail="sandbox is not ready")
        result = await current.run(
            ExecutionRequest(argv=("/bin/sh", "-c", "printf fastapi-lifespan"))
        )
        if result.exit_code != 0:
            raise RuntimeError("the fixed sandbox command failed")
        if result.termination.state != "terminated" or not result.termination.resources_released:
            raise RuntimeError("the sandbox boundary was not verified and released")
        return {
            "exit_code": result.exit_code,
            "output": result.stdout.decode("utf-8"),
            "termination": result.termination.state,
        }

    return app


def main(connection: str, image: str, allow_rootful: bool = False) -> None:
    backend = PodmanBackend(
        PodmanBackendConfiguration(connection=connection, image=image, allow_rootful=allow_rootful)
    )
    with TestClient(create_app(backend)) as client:
        response = client.get("/run")
    expected = {
        "exit_code": 0,
        "output": "fastapi-lifespan",
        "termination": "terminated",
    }
    if response.status_code != 200 or response.json() != expected:
        raise RuntimeError(f"FastAPI sandbox request failed: {response.status_code}")
    print("FastAPI status:", response.status_code)
    print("Sandbox output:", response.json()["output"])
    print("Termination:", response.json()["termination"])
    print("Lifespan cleanup: completed")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--connection", required=True)
    parser.add_argument("--image", required=True, help="Local image containing /bin/sh")
    parser.add_argument(
        "--allow-rootful", action="store_true", help="Explicit privileged-engine opt-in"
    )
    arguments = parser.parse_args()
    main(arguments.connection, arguments.image, arguments.allow_rootful)
