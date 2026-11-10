# 14. Checkpoint architecture

## Scope

Execution checkpoints capture a running process tree and restore it in a new
boundary. They are implemented only by `PodmanBackend` on a rootful
engine, using CRIU through `podman container checkpoint` and `restore`. Every other
backend raises `SandboxCapabilityError`.

![Checkpoint and restore through a verified artifact](../assets/diagrams/checkpoint-flow.png)

## Preparation

- The Podman backend reports `CHECKPOINTS` as `LIMITED` on a rootful engine and
  `UNSUPPORTED` on a rootless one.
- An instance that will checkpoint must list `Capability.CHECKPOINTS` in
  `required_capabilities`. Podman accepts it at `LIMITED` and runs a live CRIU probe
  in `prepare()`; a failed probe rejects the policy.
- Checkpoints cannot be combined with a workspace, an instance budget or a writable
  root.

## Checkpoint

`ExecutionHandle.checkpoint(key, *, leave_running=True)` requires a running,
unpaused execution whose policy does not disable `CHECKPOINTS`. By default the
backend dumps the container while leaving it running. With `leave_running=False`
the dump stops the workload, so a later restore moves it rather than copying it;
the execution then ends as cancelled and `cancel()` returns its verified
termination report.

CRIU captures the whole process tree in the container: memory, registers,
threads, inherited file descriptors and files on the container's tmpfs.
With crun, established TCP connections are dumped but closed on restore; their
peers see a reset. runc's restore cannot close them, so the backend does not ask
CRIU to dump them there: checkpointing a workload that holds one fails closed, and
runc leaves a restored container's loopback interface down.

The runtime seals an `EXECUTION_CHECKPOINT` manifest with format
`backend-checkpoint` and publishes it to the artifact store. The manifest records
the capturing environment from `Backend.artifact_environment()`: for Podman, the
engine version, kernel, architecture, OCI runtime and its version, and the image
ID. `Sandbox(artifact_secrets=...)` refuses to publish an archive that contains a
configured secret.
The optional signing configuration in the
[snapshot architecture](13-snapshot-architecture.md) applies to checkpoints too.

## Restore

`SandboxInstance.restore(key, *, timeout=None)` fetches the artifact, verifies key,
kind, producing backend, format, size and digest, and passes the verified file to
`restore_boundary()`. The result is a new `ExecutionHandle` with its own execution ID
and boundary, subject to the same admission limit, deadline and verified
termination as any execution.

Before restoring, `Backend.check_restore_environment()` compares the recorded
environment with the current one. Podman refuses a restore when the
architecture, OCI runtime or image differs, the Podman major version differs, or
the kernel or OCI runtime is older than the capturing one. Manifests published
before environment recording carry no environment and are not compared. Output already delivered before the checkpoint is not
replayed.

## Limits

- The environment check is a conservative precondition, not a guarantee: the CRIU
  version and kernel configuration are not compared, so a restore can still fail.
- Sockets are not restored live, and nothing restores into an already running
  process.
- A checkpoint contains process memory, so it must be treated as sensitive as the
  workload's data. Secret scanning finds only the literal configured values, not
  encoded or compressed copies.
- `RemoteBackend` proxies checkpoint and restore, bounded at 16 GiB, so a stopping
  checkpoint on one server can be restored on another. Both servers need
  compatible engines; the live test uses two servers over one engine.

See the [checkpoints guide](../guides/checkpoints.md).
