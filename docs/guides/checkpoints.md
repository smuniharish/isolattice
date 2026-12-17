# Checkpoints

A checkpoint saves a **running** execution, including its memory and process state,
so it can resume later in a new instance. Isolattice implements checkpoints only with
CRIU on a **rootful** Podman engine.

!!! warning "Privileged engine required"
    Podman containers share the host kernel; kernel or engine exploits are out of
    scope. Checkpoints need a rootful engine (`allow_rootful=True`), which grants far
    more authority than rootless Podman; see
    [rootful and rootless engines](../backends/podman.md#rootful-and-rootless-engines).
    A checkpoint archive contains workload memory, including any secrets the workload
    held. Store it as carefully as the workload itself and restore only archives you
    produced.

## Support

| Backend | Checkpoints |
| --- | --- |
| Podman, rootful engine | LIMITED: CRIU through `podman container checkpoint/restore` |
| Podman, rootless engine | rejected |
| Linux namespaces, Windows Job Object, Windows AppContainer, Docker API, Kubernetes | rejected |

For files only, use [snapshots](snapshots.md) instead; they work on more backends.

## Prerequisites

- A rootful Podman connection with CRIU installed and working on the engine host.
- On Linux, the Isolattice process must run as root: Podman's Linux client refuses
  `checkpoint` and `restore` from any other user, even against a rootful engine.
  Without root, discovery reports `CHECKPOINTS` unsupported and policies that require
  it fail closed. Windows and macOS clients have no such restriction.
- `PodmanBackendConfiguration(..., allow_rootful=True)`.
- An artifact store: `SandboxConfiguration(artifact_store=...)`.
- A policy that requires `Capability.CHECKPOINTS`. At `Sandbox.create()` the backend
  then checkpoints a throwaway hardened probe container to prove CRIU works, and fails
  closed if it does not.
- The policy must not set an `instance_budget` or `read_only_root=False`; Podman
  rejects those together with checkpoints. `workspace=True` is allowed: see
  [workspaces](#workspaces).

## Checkpoint and restore

```python
from isolattice import CheckpointRequest, CheckpointRestoreRequest
from isolattice import (
    Capability,
    ExecutionRequest,
    LocalArtifactStore,
    LocalArtifactStoreConfiguration,
    PodmanBackend,
    PodmanBackendConfiguration,
    Sandbox,
    SandboxConfiguration,
    SandboxCreateRequest,
    SandboxPolicy,
)

COUNTER = ExecutionRequest(
    argv=("/bin/sh", "-c", "i=0; while [ $i -le 99 ]; do echo $i; i=$((i+1)); sleep 0.1; done")
)
policy = SandboxPolicy(
    execution_timeout=120,
    required_capabilities=(Capability.CHECKPOINTS,),
)


async def checkpoint_and_resume() -> bytes:
    backend = PodmanBackend(
        PodmanBackendConfiguration(
            connection="podman-machine-default-root",
            image="localhost/tools:latest",
            allow_rootful=True,
        )
    )
    store = LocalArtifactStore(LocalArtifactStoreConfiguration("/srv/isolattice/artifacts"))
    async with Sandbox(SandboxConfiguration(backend=backend, artifact_store=store)) as sandbox:
        async with await sandbox.create(SandboxCreateRequest(policy=policy)) as source:
            handle = await source.start(COUNTER)
            stream = handle.output()
            async for chunk in stream:
                if b"5\n" in chunk.data:
                    break
            # leave_running=False stops the source as part of the dump: a move.
            await handle.checkpoint(CheckpointRequest("checkpoints/counter-1", leave_running=False))
            await handle.cancel(CancellationRequest())

        async with await sandbox.create(SandboxCreateRequest(policy=policy)) as target:
            resumed = await target.restore(
                CheckpointRestoreRequest("checkpoints/counter-1", timeout=60)
            )
            async for _ in resumed.output():
                pass
            result = await resumed.wait()
            return result.stdout
```

What happens:

1. `handle.checkpoint(CheckpointRequest(key))` runs `podman container checkpoint --leave-running
   --export`, and the source keeps running; cancel it when you are done with it.
   With `leave_running=False` the dump stops the source instead, so the restore
   moves the workload. The source execution then ends as cancelled, and `cancel()`
   returns its verified termination report. The call raises `SandboxStateError`
   unless the execution is running and not paused.
2. The archive and its SHA-256 manifest are published under `key`, with an
   `artifact.published` event. The manifest records the capturing environment:
   Podman version, kernel, architecture, OCI runtime and its version, and image
   ID. With `SandboxConfiguration(artifact_secrets=...)`, an archive containing a configured
   secret is refused before publication. Optional caller-configured signing applies to
   checkpoints as well as filesystem snapshots; see the
   [signing API](../api/signing.md).
3. `instance.restore(CheckpointRestoreRequest(key, timeout=...))` fetches the archive, re-verifies size and
   digest, and checks that the checkpointed container spec still has the hardened
   shape (unprivileged user, no capabilities, read-only root, private namespaces, no
   devices, seccomp). It refuses an incompatible environment: a different
   architecture, OCI runtime, image or Podman major version, or an older kernel or
   OCI runtime. It then restores the container and returns an `ExecutionHandle`.
4. Output from the resumed workload starts after the checkpoint; earlier log lines are
   filtered by a helper that runs with `PodmanBackendConfiguration(helper_interpreter=...)`.

The resumed execution counts against `max_concurrent_executions` and ends through the
normal [termination path](process-tree-termination.md). A checkpoint from another
backend, or an artifact of another kind, is rejected with `SandboxArtifactError`.

## What is restored

CRIU restores the whole process tree in the container: memory, registers, threads,
inherited file descriptors and files on the container's tmpfs. Sockets depend on
the engine's OCI runtime:

- **crun:** established TCP connections are dumped. By default they are closed on
  restore (`--tcp-close`), so peers see a reset; reconnect after a restore. Pass
  `keep_connections=True` to restore them alive instead (see below).
- **runc:** its restore can neither close nor re-establish connections, so
  checkpointing a workload that holds an established TCP connection fails with
  `SandboxBackendError`, and `keep_connections=True` raises
  `SandboxCapabilityError`. Listening sockets are restored, but the restored
  container's loopback interface is down, so even local connections fail.

### Keeping TCP connections

With crun, setting `keep_connections=True` in `CheckpointRestoreRequest` re-establishes the connections
CRIU dumped, so both ends of a connection inside the workload keep their state:

```python
async def move_with_connections(source_handle, target) -> None:
    # The source must be stopped by the dump and removed before the restore.
    await source_handle.checkpoint(CheckpointRequest("checkpoints/server", leave_running=False))
    await source_handle.cancel(CancellationRequest())
    resumed = await target.restore(
        CheckpointRestoreRequest("checkpoints/server", keep_connections=True)
    )
    await resumed.wait()
```

Podman restores such a container only under its original name, so the restore
refuses with `SandboxExecutionError` while the checkpointed container still exists,
then renames the restored container to the target instance's owned name. Because
checkpoints need `network=NetworkAccess.NONE`, the kept connections are loopback
connections inside the workload. The live test keeps a client and server connected
across a move and checks that no message is lost.

### Workspaces

An instance with `workspace=True` can checkpoint its executions. The workspace
volume is not copied into the archive (`--ignore-volumes`): it stays with the
instance, and the restore checks that the archived container spec mounts exactly
this instance's workspace. A workspace checkpoint therefore restores only into the
instance that took it; any other instance refuses it with `SandboxArtifactError`.
Use a [workspace snapshot](snapshots.md) to carry files elsewhere. See the
[workspace checkpoint example](https://github.com/smuniharish/isolattice/blob/main/examples/13-checkpoints/podman_workspace_checkpoint.py).

### Not supported

- Restoring into an already running process: CRIU always creates a new process
  tree, so a restore starts a new execution.
- Checkpoints on rootless engines: the Podman backend requires a rootful engine
  for CRIU checkpoint/restore and reports `CHECKPOINTS` unsupported on rootless
  engines. Rootless support would need a verified privilege and containment
  model; see the [CRIU Podman guide](https://www.criu.org/Podman).

The environment check does not compare CRIU versions or kernel configuration, so a
restore can still fail; it then fails closed.

Through the [remote service](remote-execution.md), the same calls move a workload
between servers; archives up to 16 GiB are transferred and digest-checked.

## Sizing and time

Checkpoints of large processes take time and space. `PodmanBackendConfiguration(transfer_timeout=...)`
(default 300 seconds) bounds checkpoint export and restore import. Archives are
staged in `SandboxConfiguration(staging_directory=...)`: put it on storage that is private to the
service, because staged checkpoints hold workload memory.

## Examples and design

- [Checkpoint example](https://github.com/smuniharish/isolattice/blob/main/examples/13-checkpoints/podman_checkpoint.py)
- [Workspace checkpoint example](https://github.com/smuniharish/isolattice/blob/main/examples/13-checkpoints/podman_workspace_checkpoint.py)
- [Checkpoint architecture](../architecture/14-checkpoint-architecture.md)
- [Podman backend](../backends/podman.md)
