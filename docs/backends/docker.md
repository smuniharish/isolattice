# Docker backend

`DockerBackend` runs each execution in its own hardened container through the Docker
CLI and one explicit Docker Engine API endpoint. It applies per-execution memory, CPU
and process limits and a size-capped `/tmp`, and verifies them from inside the
container before the workload starts. On a native Docker Engine it also provides a
persistent `/workspace` volume, an opt-in writable root, and workspace and
root-filesystem snapshots. It has no checkpoints or instance budgets.

!!! warning "Shared host kernel"
    Containers share the host kernel; kernel or engine exploits are out of scope,
    and the engine, image and host are trusted. Status: implemented; verified live
    in CI against the GitHub Ubuntu runner's rootful Docker Engine and locally
    against rootful Docker Engine 29.1.3 (cgroup v2) in WSL. Plain executions were
    also verified against Podman's Docker-compatible API, which refuses
    workspaces, writable roots and snapshots.

## Requirements

- The `docker` CLI on `PATH`, or passed as `executable=`.
- An endpoint whose engine reports seccomp. It must be rootless unless you pass
  `allow_rootful=True`.
- An image already on the engine that provides a POSIX `/bin/sh` for the verifying
  prelude. Isolattice never pulls images.
- cgroup v2 on the engine for memory, CPU and process limits.

## Configuration

| Parameter | Default | Meaning |
| --- | --- | --- |
| `host` | required | Endpoint passed as `--host`, for example `unix:///run/user/1000/docker.sock` or `npipe:////./pipe/docker_engine` |
| `image` | required | Local image name or ID |
| `executable` | `None` | Path to `docker`; `None` searches `PATH` |
| `command_timeout` | `15.0` | Seconds allowed for each control command |
| `allow_rootful` | `False` | Accept a rootful engine; otherwise rootful engines are refused |
| `transfer_timeout` | `300.0` | Seconds allowed for each workspace or snapshot transfer |
| `runner` | `None` | [`CommandRunner`](../guides/custom-integrations.md#custom-command-runner) that starts CLI processes |

`DOCKER_HOST` and CLI contexts are never consulted, and a missing endpoint never falls
back to another engine. Discovery records the server identity: a Podman service is
reported as Podman, not as Docker Engine.

## Example

```python
import asyncio

from isolattice import (
    DockerBackend,
    DockerBackendConfiguration,
    ExecutionRequest,
    Sandbox,
    SandboxConfiguration,
    SandboxCreateRequest,
    SandboxPolicy,
)


async def main() -> None:
    backend = DockerBackend(
        DockerBackendConfiguration(
            host="npipe:////./pipe/docker_engine",
            image="docker.io/library/alpine:3.22",
        )
    )
    policy = SandboxPolicy(memory_bytes=64 * 1024**2)
    async with Sandbox(SandboxConfiguration(backend=backend)) as sandbox:
        async with await sandbox.create(SandboxCreateRequest(policy=policy)) as instance:
            result = await instance.run(ExecutionRequest(argv=("/bin/sh", "-c", "id -u")))
            print(result.stdout.decode(), end="")


asyncio.run(main())
```

## Enforced configuration

Each container runs with a read-only root, `--network none`, UID 65534, every
capability dropped, `no-new-privileges`, the engine's default seccomp filter, a
size-capped `/tmp` tmpfs and the requested cgroup limits. After creation the container
is inspected and must match the plan, including `nr_inodes` when `scratch_inodes` is
set. A shell prelude then reads capabilities,
`NoNewPrivs`, seccomp mode, UID, cgroup limits and the `/tmp` size from inside the
container before executing argv. Any mismatch fails closed and removes the container.

`prepare` rejects `network` other than `NONE` and `instance_budget`. It rejects
requiring `DISK_LIMIT` together with `workspace=True` or `read_only_root=False`,
because neither the volume nor the writable layer has a quota. On Podman's
Docker-compatible API it also rejects `workspace=True`, `read_only_root=False` and
`scratch_inodes`, which cannot be verified there.

## Workspaces and snapshots

With `workspace=True`, `prepare` creates one local volume named
`isolattice-<sandbox>-workspace` and labelled `io.isolattice.sandbox`. Every execution
mounts it at `/workspace` with `volume-nocopy`, and inspection must show exactly that
volume, read-write, from the `local` driver. The volume root is made owned by UID
65534 through a never-started helper container, and its ownership is read back before
the instance is returned.

`instance.snapshot(SnapshotRequest(key))` and `Sandbox.create(SandboxCreateRequest(workspace_snapshot=key))` stream the
volume through `docker cp` and a never-started helper container. The helper has no
network, no capabilities, `no-new-privileges` and UID 65534, and it is removed
after every transfer. Imported archives must pass Isolattice's workspace validation.
Every member is then re-owned by UID 65534 with set-ID and sticky bits cleared, and
special files, absolute names and traversing names are rejected.

`handle.snapshot_container(ContainerSnapshotRequest(key))` pauses the running container, verifies that it is
paused, writes `docker export` and resumes it. `Sandbox.create(SandboxCreateRequest(container_snapshot=key))`
imports the validated archive with `docker import` as an image labelled with the new
sandbox, and runs every execution from it. Closing the instance removes the helper,
the volume and the imported image, and verifies that each is gone.

Snapshots are cold filesystem state, never process memory. A root snapshot excludes
`/workspace` and `/tmp`, and Docker artifacts restore only into `DockerBackend`.

## Capabilities

| Capability | Reported state | Reason |
| --- | --- | --- |
| `MEMORY_LIMIT`, `CPU_LIMIT`, `PROCESS_LIMIT` | SUPPORTED with cgroup v2 | Read from the workload cgroup before exec |
| `RESOURCE_LIMITS` | LIMITED with cgroup v2 | Per-execution limits only |
| `FILESYSTEM_ISOLATION` | LIMITED | Engines may add writable tmpfs mounts such as `/dev/shm` |
| `NETWORK_ISOLATION` | LIMITED | Network mode `none`; only loopback exists |
| `PROCESS_ISOLATION` | LIMITED | Private PID namespace; the engine and kernel are trusted |
| `VERIFIED_TERMINATION` | LIMITED | Engine-reported state and owned container removal |
| `ENVIRONMENT_ISOLATION` | LIMITED | The Docker API cannot unset the image environment |
| `DISK_LIMIT` | LIMITED | `/tmp` is capped; other engine tmpfs mounts are bounded only by memory |
| `WORKSPACE` | SUPPORTED on Docker Engine | Owned local volume verified in each container; UNSUPPORTED on Podman's Docker-compatible API |
| `SNAPSHOTS` | SUPPORTED with a qualified freezer | Workspace export and import plus paused root exports; LIMITED rootless on cgroup v1 (no root snapshots); UNSUPPORTED on Podman's Docker-compatible API |
| `CHECKPOINTS` | UNSUPPORTED | Not implemented for Docker |
| `PAUSE` | SUPPORTED on cgroup v2 or rootful | `docker pause` freezes the container cgroup; UNSUPPORTED rootless on cgroup v1 |
| `INSTANCE_LIMITS` | UNSUPPORTED | No aggregate cgroup shared by several containers |
| `RESOURCE_MONITORING` | UNSUPPORTED | Resource usage is not read from the Docker API |

## Limitations

- Each execution is a separate container. Only `/workspace` persists between
  executions; a root snapshot captures the snapshotted execution's layer only.
- Workspace volumes and writable layers have no disk quota.
- The image environment (including `PATH`) is retained. Still use absolute `argv[0]`.
- The engine, image, host kernel and endpoint are trusted. Never pass the API socket
  into workloads.
- Environment values and command arguments are visible to the engine owner.
- Only containers carrying both `io.isolattice.sandbox` and `io.isolattice.execution`
  labels, and volumes and images carrying the `io.isolattice.sandbox` label, are
  removed.
- Use a dedicated engine or restrict its API to the Isolattice operator. Labels are
  mutable, so do not let another principal create, relabel, replace or delete
  Isolattice resources.
- In-process cleanup removes the workspace volume by name after checking its owner
  and per-session allocation labels; inspection and removal are not atomic. A
  present volume with missing or wrong labels fails cleanup rather than being
  treated as absent.
- Restart recovery through the [remote service](remote.md) uses only journaled
  evidence: the engine's daemon ID and each execution's container ID, checked
  against the container's labels. Docker has no immutable volume identity, so a
  workspace volume still present after a restart is left untouched, as is any
  owned volume or image the journal does not record. Workspace transfer helpers
  and snapshot images are journaled without an identity, so a crashed session that
  used them is never reconciled automatically. Such sessions stay unreconciled
  until an operator verifies and removes the resources and
  [resolves the session](../guides/remote-execution.md#recover-unreconciled-sessions).

## Live testing

[test_docker_backend.py](https://github.com/smuniharish/isolattice/blob/main/tests/integration/test_docker_backend.py)
uses the `docker` marker and skips unless `ISOLATTICE_TEST_DOCKER_HOST` and
`ISOLATTICE_TEST_DOCKER_IMAGE` are set. Optional: `ISOLATTICE_TEST_DOCKER_EXECUTABLE`
and `ISOLATTICE_TEST_DOCKER_ROOTFUL` (`0` or `1`). See
[conftest.py](https://github.com/smuniharish/isolattice/blob/main/tests/conftest.py).

```powershell
$env:ISOLATTICE_TEST_DOCKER_HOST = "npipe:////./pipe/docker_engine"
$env:ISOLATTICE_TEST_DOCKER_IMAGE = "docker.io/library/alpine:3.22"
uv run pytest -m docker
```

The suite runs the
[isolated run](https://github.com/smuniharish/isolattice/blob/main/examples/09-container-integrations/docker_isolated_run.py)
and [snapshot](https://github.com/smuniharish/isolattice/blob/main/examples/12-snapshots/docker_snapshots.py)
examples. CI fails if any labelled container, volume or image remains afterwards.

## Related

- [Podman backend](podman.md)
- [Docker compared with Isolattice](../comparisons/docker-vs-isolattice.md)
- [Container backend architecture](../architecture/16-container-backend-architecture.md)
- [Resource limits](../guides/resource-limits.md)
