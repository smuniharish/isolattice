"""Drain a job queue with background workers that share a bounded sandbox pool.

A producer enqueues jobs; three worker tasks take jobs from an ``asyncio.Queue``
and run each one on a ``SandboxPool`` of two instances, so at most two workloads
run at a time however many workers are waiting. A job that crashes is recorded
as failed rather than stopping its worker, and a ``None`` sentinel per worker
shuts the workers down once the queue is drained. Leaving the pool verifies and
releases every instance.
"""

from __future__ import annotations

import argparse
import asyncio

from isolattice import (
    ExecutionRequest,
    PodmanBackend,
    PodmanBackendConfiguration,
    PythonExecutionRequest,
    Sandbox,
    SandboxConfiguration,
    SandboxPolicy,
    SandboxPool,
    SandboxPoolConfiguration,
)

WORKERS = 3
JOB = "import sys; n = int(sys.argv[1]); sys.exit(3) if n == 4 else print(n * 10)"


async def worker(
    pool: SandboxPool,
    python: str,
    queue: asyncio.Queue[int | None],
    results: dict[int, str],
) -> None:
    while (job := await queue.get()) is not None:
        try:
            result = await pool.run(
                ExecutionRequest.python(
                    PythonExecutionRequest(JOB, args=(str(job),), interpreter=python)
                )
            )
            if not result.termination.resources_released:
                raise RuntimeError(f"job {job} was not cleaned up")
            results[job] = result.stdout.decode().strip() if result.exit_code == 0 else "failed"
        finally:
            queue.task_done()
    queue.task_done()


async def main(connection: str, image: str, python: str) -> None:
    queue: asyncio.Queue[int | None] = asyncio.Queue(maxsize=4)
    results: dict[int, str] = {}
    async with (
        Sandbox(
            SandboxConfiguration(
                backend=PodmanBackend(
                    PodmanBackendConfiguration(connection=connection, image=image)
                )
            )
        ) as sandbox,
        SandboxPool(
            SandboxPoolConfiguration(sandbox, size=2, policy=SandboxPolicy(execution_timeout=60))
        ) as pool,
        asyncio.TaskGroup() as group,
    ):
        for _ in range(WORKERS):
            group.create_task(worker(pool, python, queue, results))
        for job in range(8):
            await queue.put(job)
        for _ in range(WORKERS):
            await queue.put(None)
        await queue.join()
    expected = {job: ("failed" if job == 4 else str(job * 10)) for job in range(8)}
    if results != expected:
        raise RuntimeError(f"unexpected results: {results}")
    print("Jobs processed:", len(results))
    print("Failed jobs:", [job for job, outcome in results.items() if outcome == "failed"])
    print("Outputs:", ", ".join(results[job] for job in sorted(results)))
    print("Pool released after workers stopped: True")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--connection", required=True, help="rootless Podman connection name")
    parser.add_argument("--image", required=True, help="local image containing Python")
    parser.add_argument(
        "--python", default="/usr/local/bin/python3", help="absolute interpreter path in the image"
    )
    arguments = parser.parse_args()
    asyncio.run(main(arguments.connection, arguments.image, arguments.python))
