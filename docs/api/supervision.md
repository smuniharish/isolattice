# Pools and supervision

`SandboxPool` keeps a fixed number of instances, each running at most one execution
at a time, and bounds the callers waiting for an instance with `max_pending`.
`map()` keeps request order and runs at most `size` requests at once. An instance
whose cleanup failed, whose termination was uncertain or that has a pending late
cleanup is never reused: the pool closes it and creates a replacement.

`run_supervised()` restarts a workload under a `RestartPolicy`. It restarts only
after the failed attempt's termination was verified and, when given an instance,
only while that instance is healthy. Each restart emits `execution.restarting` and
waits for an exponential back-off delay. Cleanup failures and uncertain
terminations are raised, never retried.

```python
import asyncio

from isolattice import (
    ExecutionRequest,
    PodmanBackend,
    PodmanBackendConfiguration,
    RestartPolicy,
    Sandbox,
    SandboxConfiguration,
    SandboxPolicy,
    SandboxPool,
    SandboxPoolConfiguration,
    SupervisedExecutionRequest,
    run_supervised,
)


async def main() -> None:
    backend = PodmanBackend(
        PodmanBackendConfiguration(
            connection="podman-machine-default", image="docker.io/library/alpine:3.22"
        )
    )
    async with Sandbox(SandboxConfiguration(backend=backend)) as sandbox:
        async with SandboxPool(
            SandboxPoolConfiguration(sandbox, size=2, policy=SandboxPolicy())
        ) as pool:
            requests = [ExecutionRequest(argv=("echo", str(n))) for n in range(4)]
            results = await pool.map(requests)
            supervised = await run_supervised(
                SupervisedExecutionRequest(
                    pool,
                    ExecutionRequest(argv=("/bin/sh", "-c", "exit 0")),
                    restart=RestartPolicy(max_restarts=2, restart_exit_codes=frozenset({75})),
                )
            )
        print([r.stdout for r in results], len(supervised.restarts))


asyncio.run(main())
```

A pool does not share state between its instances. Restarting is not a containment
mechanism: every attempt still runs in its own verified boundary.

::: isolattice.SandboxPoolConfiguration

::: isolattice.SandboxPool

::: isolattice.RestartPolicy

::: isolattice.SupervisedExecutionRequest

::: isolattice.run_supervised

::: isolattice.SupervisedResult

::: isolattice.FailedAttempt

## Parent shutdown

`shutdown_on_signals()` cancels the task that entered it on the first SIGINT,
SIGTERM or SIGHUP (SIGINT or SIGBREAK on Windows), so every `async with` owner
inside unwinds through verified termination and cleanup. It must be entered on
the main thread. It cannot help when the parent is killed outright (SIGKILL,
`TerminateProcess`); backends bind boundaries to the parent for that case.

```python
from isolattice import (
    ExecutionRequest,
    PodmanBackend,
    Sandbox,
    SandboxConfiguration,
    SandboxCreateRequest,
    shutdown_on_signals,
)


async def serve(backend: PodmanBackend) -> None:
    async with shutdown_on_signals() as shutdown:
        async with Sandbox(SandboxConfiguration(backend=backend)) as sandbox:
            async with await sandbox.create(SandboxCreateRequest()) as instance:
                await instance.run(ExecutionRequest(argv=("sleep", "20")))
    if shutdown.received is not None:
        print("stopped by", shutdown.received.name)
```

::: isolattice.shutdown_on_signals

::: isolattice.ShutdownSignals

::: isolattice.ShutdownSignalsConfiguration

::: isolattice.default_shutdown_signals
