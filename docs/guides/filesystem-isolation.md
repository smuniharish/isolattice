# Filesystem isolation

This guide shows how to control what a workload can read and write: the root
filesystem, scratch space under `/tmp`, a persistent per-instance workspace and
host directories bind-mounted into a container.

!!! warning "Shared-kernel backends"
    Container, namespace and AppContainer backends share the host or node kernel,
    so kernel and engine exploits are out of scope. The Windows Job Object backend
    leaves the caller's filesystem access in place. Read the
    [threat model](../security/threat-model.md) before relying
    on any filesystem restriction.

## The policy fields

Five `SandboxPolicy` fields shape the filesystem view:

| Field | Default | Effect |
| --- | --- | --- |
| `read_only_root` | `True` | Mount the image or host root read-only. |
| `scratch_bytes` | `None` | Size cap for the per-execution `/tmp`; required for `Capability.DISK_LIMIT`. |
| `workspace` | `False` | Give the instance one writable directory shared by its executions. |
| `workspace_bytes` | `None` | Size cap for the workspace (Podman only); satisfies `Capability.DISK_LIMIT`. |
| `mounts` | `()` | Bind host directories or files into the sandbox (Podman only). |

Each backend accepts only the combinations it can enforce. Anything else raises
`SandboxCapabilityError` from `Sandbox.create()` before a workload starts.

| Backend | `read_only_root` | `scratch_bytes` | `workspace` | `workspace_bytes` | Workspace path |
| --- | --- | --- | --- | --- | --- |
| Linux namespaces | must be `True` | yes | yes | rejected | `/workspace` |
| Windows Job Object | must be `False` | rejected | rejected | rejected | - |
| Windows AppContainer | must be `True` | rejected | yes | rejected | `/workspace` (a host directory) |
| Podman | `True` or `False` | yes | yes | yes (tmpfs volume) | `/workspace` (a named volume) |
| Docker API | `True`, or `False` on Docker Engine | yes | yes on Docker Engine | rejected | `/workspace` (a named volume) |
| Kubernetes | must be `True` | yes (memory-backed `emptyDir`) | with `KubernetesBackendConfiguration(workspace_bytes=...)` | rejected; size the claim on the backend | `/workspace` (a PersistentVolumeClaim) |
| macOS Seatbelt | must be `True` | rejected | yes | rejected | `/workspace` (a private host directory) |

`Capability.FILESYSTEM_ISOLATION` is SUPPORTED by the Linux namespace backend and
LIMITED by AppContainer, Podman, Docker and Kubernetes. The Windows Job Object
backend reports it UNSUPPORTED (LIMITED with `restricted_token=True`): workloads there
see the host filesystem with the caller's rights. See
[capabilities](../reference/capabilities.md) for the full matrix.

## Read-only root with bounded scratch space

The default policy already mounts the root read-only. Add `scratch_bytes` to cap
`/tmp`, and require `DISK_LIMIT` so a backend that cannot cap it fails closed:

```python
import asyncio

from isolattice import (
    Capability,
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
        PodmanBackendConfiguration(
            connection="podman-machine-default", image="localhost/tools:latest"
        )
    )
    policy = SandboxPolicy(
        scratch_bytes=16 * 1024 * 1024,
        required_capabilities=(Capability.DISK_LIMIT,),
    )
    async with Sandbox(SandboxConfiguration(backend=backend)) as sandbox:
        async with await sandbox.create(SandboxCreateRequest(policy=policy)) as instance:
            result = await instance.run(
                ExecutionRequest(argv=("/bin/sh", "-c", "touch /etc/x || echo read-only"))
            )
            print(result.stdout.decode())


asyncio.run(main())
```

`scratch_bytes` must be a positive integer. Podman, Docker and Kubernetes mount
`/tmp` as a size-capped tmpfs whose pages count against the execution's memory
limit. Kubernetes additionally requires a multiple of 4096 bytes.

`scratch_inodes` caps the number of files and directories in that tmpfs (the
tmpfs `nr_inodes` option, which also counts `/tmp` itself), so a workload cannot
exhaust kernel memory with many empty files. It requires `scratch_bytes`. The Linux
namespace backend and Docker Engine enforce it; Docker verifies the option on the
inspected container before the workload starts. Podman (including its
Docker-compatible API) and Kubernetes cannot apply it and reject the policy.

## A persistent workspace

`workspace=True` creates one writable directory owned by the instance. Every
execution of the instance sees it at `SandboxInstance.workspace_path`; it is removed
when the instance closes.

```python
from isolattice import ExecutionRequest, SandboxPolicy, SandboxCreateRequest

policy = SandboxPolicy(workspace=True)


async def build(sandbox) -> None:
    async with await sandbox.create(SandboxCreateRequest(policy=policy)) as instance:
        path = instance.workspace_path
        await instance.run(ExecutionRequest(argv=("/bin/sh", "-c", f"echo data > {path}/x")))
        result = await instance.run(ExecutionRequest(argv=("/bin/cat", f"{path}/x"), cwd=path))
        print(result.stdout)
```

An uncapped workspace has no disk quota, which is why Podman reports broad
`RESOURCE_LIMITS` as LIMITED, and Podman refuses to combine it with a required
`DISK_LIMIT`. To keep a workspace beyond the instance, publish a
[workspace snapshot](snapshots.md).

### A capped workspace (Podman only)

`workspace_bytes` turns the Podman workspace volume into a size-capped tmpfs.
Writes beyond the cap fail with `ENOSPC`, and `DISK_LIMIT` may then be required:

```python
from isolattice import Capability, SandboxPolicy

policy = SandboxPolicy(
    workspace=True,
    workspace_bytes=64 * 1024 * 1024,
    required_capabilities=(Capability.WORKSPACE, Capability.DISK_LIMIT),
)
```

A tmpfs loses its contents when its last mount goes away, so the instance keeps the
volume mounted in an owned holder pod (the engine's infra container, networking
disabled) until it closes. Before each execution starts, the backend verifies the
volume's tmpfs options and that it is still held, and fails closed otherwise. The
data lives in host (or Podman machine) memory; pages are charged to the memory
cgroup of the execution that wrote them, so set `memory_bytes` above the workspace
writes an execution makes. Snapshots of a capped workspace work as usual. Linux namespaces,
AppContainer, Docker, Kubernetes and macOS refuse `workspace_bytes`. See the
[workspace quota example](https://github.com/smuniharish/isolattice/blob/main/examples/04-resource-management/podman_workspace_quota.py).

## A writable container root (Podman only)

On Podman, `read_only_root=False` gives each execution a writable container layer.
That layer has no disk quota, so Podman rejects it together with a required
`DISK_LIMIT` or `CHECKPOINTS`. It enables [container snapshots](snapshots.md).

## Host paths visible to native backends

The native backends build a filesystem view from host paths you choose:

- `LinuxNamespaceBackendConfiguration(read_only_paths=...)` lists the host directories bound
  read-only into the new mount namespace. The default is
  `/usr`, `/bin`, `/sbin`, `/lib`, `/lib32`, `/lib64`, `/libx32` and `/etc`.
- `MacOSSeatbeltBackendConfiguration(read_only_paths=...)` lists the host paths the Seatbelt profile
  lets workloads read and execute; everything else is denied except the execution's
  scratch directory and the workspace. Add `sys.base_prefix` to run Python.
- `WindowsAppContainerBackendConfiguration(read_only_paths=...)` grants the AppContainer
  read access to the listed host paths; the default grants none. Executables must
  be readable by the AppContainer. A grant rewrites the access control list of every
  file in the tree, which is slow for large trees.
- `WindowsJobBackendConfiguration(working_directory=...)` runs workloads under that directory;
  `ExecutionRequest.cwd` maps below it. Nothing else is restricted unless
  `restricted_token=True`; see [restricted tokens](../backends/windows.md#restricted-low-integrity-tokens).

Container backends never add devices. Docker and Kubernetes never accept host
bind mounts; Podman accepts only the explicit `mounts` described below.

## Bind mounts

`SandboxPolicy.mounts` exposes host paths to a Podman container. Mounts are
read-only, `nosuid`, `nodev` and `noexec` unless a `BindMount` opts out:

```python
from isolattice import BindMount, SandboxPolicy

policy = SandboxPolicy(
    mounts=(
        BindMount("/srv/reports/input", "/data"),
        BindMount("/srv/reports/output", "/output", read_only=False),
    ),
)
```

Every mount adds `Capability.BIND_MOUNTS` to `required_capabilities`, so every
backend except Podman, and every remote session, refuses the policy instead of
ignoring the mounts. When the sandbox is created, Podman:

1. resolves each source's symbolic links on the client host and refuses missing
   paths, sockets, devices, pipes and filesystem roots;
2. passes the resolved path to `--mount type=bind` with `nosuid` and `nodev`, plus
   `ro` and `noexec` unless the mount opts out;
3. inspects each created container and refuses to start it unless the bind
   sources, targets and options match exactly, with no extra mounts.

Things to know:

- **Writable mounts change host files.** The workload runs as uid 65534 inside a
  user namespace, so on a rootless engine the host directory must be writable by
  the mapped user (for example mode `0777` on a throwaway directory).
- **Resolution happens once.** A path component replaced between resolution and
  the engine's mount is followed by the engine. Mount only directories that
  untrusted users cannot rename or replace.
- **Windows hosts.** Sources must be drive-letter paths; the Podman machine sees
  them under `/mnt/<drive>/`. Directories made with an owner-only ACL, including
  `tempfile.mkdtemp()` and `os.mkdir(path, 0o700)` on Python 3.13+, are not
  readable by the machine and fail at container creation.
- **SELinux hosts.** Isolattice never relabels host paths. Label sources for
  container access yourself, or the workload sees permission errors.
- Mounts cannot be combined with checkpoints.

The [mounts and network example](https://github.com/smuniharish/isolattice/blob/main/examples/03-security/podman_mounts_network.py)
shows a read-only input and a writable output mount.

## Related pages

- [Network isolation](network-isolation.md) and [resource limits](resource-limits.md)
- [Policy reference](../reference/policies.md)
- [Linux](../backends/linux.md), [Windows](../backends/windows.md) and
  [Podman](../backends/podman.md) backend pages
