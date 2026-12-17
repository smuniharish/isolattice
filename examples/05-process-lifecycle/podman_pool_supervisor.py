"""Run requests on a bounded sandbox pool and restart a crashing workload.

``SandboxPool.map`` runs requests on a fixed set of instances, at most one execution
per instance, and returns results in request order. ``run_supervised`` restarts a
workload that exits with a listed code, but only after its previous attempt's
container was verified gone. The attempt counter lives in the instance's owned
workspace volume, which is the only state that survives between executions.
"""

from __future__ import annotations

import argparse
import asyncio

from isolattice import (
    EventKind,
    ExecutionBatchRequest,
    ExecutionRequest,
    PodmanBackend,
    PodmanBackendConfiguration,
    RecordingEventSink,
    RecordingEventSinkConfiguration,
    RestartPolicy,
    Sandbox,
    SandboxConfiguration,
    SandboxCreateRequest,
    SandboxPolicy,
    SandboxPool,
    SandboxPoolConfiguration,
    ShellExecutionRequest,
    SupervisedExecutionRequest,
    run_supervised,
)

FLAKY = (
    "n=$(cat /workspace/attempts 2>/dev/null || echo 0); n=$((n+1)); "
    'echo "$n" > /workspace/attempts; '
    '[ "$n" -ge 3 ] || exit 75; echo "succeeded on attempt $n"'
)


async def main(connection: str, image: str) -> None:
    """Map requests over a pool, then supervise a workload that crashes twice."""
    events = RecordingEventSink(RecordingEventSinkConfiguration(capacity=200))
    policy = SandboxPolicy(execution_timeout=120)
    async with Sandbox(
        SandboxConfiguration(
            backend=PodmanBackend(PodmanBackendConfiguration(connection=connection, image=image)),
            event_sink=events,
        )
    ) as sandbox:
        requests = [
            ExecutionRequest.shell(
                ShellExecutionRequest('echo "task $1"', args=(str(task),), interpreter="/bin/sh")
            )
            for task in range(6)
        ]
        async with SandboxPool(SandboxPoolConfiguration(sandbox, size=2, policy=policy)) as pool:
            results = await pool.map(ExecutionBatchRequest(requests))
            print(f"Pool size: {pool.instances}")
        outputs = [result.stdout.decode().strip() for result in results]
        print(f"Results in request order: {outputs == [f'task {n}' for n in range(6)]}")
        released = all(
            result.termination.state == "terminated" and result.termination.resources_released
            for result in results
        )
        print(f"Every pooled execution released: {released}")

        restart = RestartPolicy(
            max_restarts=3, initial_delay=0.2, restart_exit_codes=frozenset({75})
        )
        async with await sandbox.create(
            SandboxCreateRequest(policy=SandboxPolicy(execution_timeout=120, workspace=True))
        ) as instance:
            supervised = await run_supervised(
                SupervisedExecutionRequest(
                    instance,
                    ExecutionRequest.shell(ShellExecutionRequest(FLAKY, interpreter="/bin/sh")),
                    restart=restart,
                )
            )
        print(f"Supervised output: {supervised.result.stdout.decode().strip()}")
        print(f"Restarts: {len(supervised.restarts)}")
        print(f"Failed exit codes: {[attempt.exit_code for attempt in supervised.restarts]}")
    restarting = [event for event in events.events if event.kind is EventKind.EXECUTION_RESTARTING]
    print(f"Restart events recorded: {len(restarting)}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--connection", required=True, help="rootless Podman connection name")
    parser.add_argument("--image", required=True, help="local image containing /bin/sh")
    arguments = parser.parse_args()
    asyncio.run(main(arguments.connection, arguments.image))
