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
    RestartPolicy,
    Sandbox,
    SandboxPolicy,
    SandboxPool,
    run_supervised,
)


async def main() -> None:
    backend = PodmanBackend(
        connection="podman-machine-default", image="docker.io/library/alpine:3.22"
    )
    async with Sandbox(backend=backend) as sandbox:
        async with SandboxPool(sandbox, size=2, policy=SandboxPolicy()) as pool:
            requests = [ExecutionRequest(argv=("echo", str(n))) for n in range(4)]
            results = await pool.map(requests)
            supervised = await run_supervised(
                pool,
                ExecutionRequest(argv=("/bin/sh", "-c", "exit 0")),
                restart=RestartPolicy(max_restarts=2, restart_exit_codes=frozenset({75})),
            )
        print([r.stdout for r in results], len(supervised.restarts))


asyncio.run(main())
```

A pool does not share state between its instances. Restarting is not a containment
mechanism: every attempt still runs in its own verified boundary.

::: isolattice.SandboxPool

::: isolattice.RestartPolicy

::: isolattice.run_supervised

::: isolattice.SupervisedResult

::: isolattice.FailedAttempt
