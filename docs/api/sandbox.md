# Sandbox

`Sandbox` binds one backend to optional artifact storage and an event sink.
`create()` resolves the policy against the backend's discovered capabilities
and returns a `SandboxInstance`; required capabilities that the backend cannot
enforce raise `SandboxCapabilityError` before any workload starts.

```python
import asyncio

from isolattice import (
    ExecutionRequest,
    PodmanBackend,
    PodmanBackendConfiguration,
    Sandbox,
    SandboxConfiguration,
    SandboxCreateRequest,
    SandboxPolicy,
)


async def main() -> None:
    backend = PodmanBackend(
        PodmanBackendConfiguration(connection="podman-machine-default", image="python:3.14-slim")
    )
    policy = SandboxPolicy()
    async with (
        Sandbox(SandboxConfiguration(backend=backend)) as sandbox,
        await sandbox.create(SandboxCreateRequest(policy=policy)) as instance,
    ):
        result = await instance.run(ExecutionRequest(argv=("python", "-c", "print(42)")))
        print(result.exit_code, result.stdout)


asyncio.run(main())
```

::: isolattice.SandboxConfiguration

::: isolattice.Sandbox

::: isolattice.SandboxInstance

::: isolattice.ExecutionHandle

::: isolattice.SnapshotRequest

::: isolattice.ContainerSnapshotRequest

::: isolattice.CancellationRequest
