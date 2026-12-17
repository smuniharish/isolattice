# macOS

macOS has two ways to run sandboxes:

- the native [`MacOSSeatbeltBackend`](#native-seatbelt-backend), which runs each
  execution as one process under a deny-default Seatbelt profile on the host;
- a container backend, where the engine enforces the boundary inside its Linux VM or
  on a remote host, with the same capabilities as on any other client:
  [Podman](podman.md) with a local Podman machine (for example one managed by
  [Podman Desktop](../guides/podman-desktop.md)) or an `ssh://` engine,
  [Docker API](docker.md) against a Docker-compatible engine, or
  [Kubernetes](kubernetes.md) through a kubeconfig context.

Use a container backend when workloads need to create processes, use the network,
have memory or CPU limits, or run as a different user.

## Native Seatbelt backend

`MacOSSeatbeltBackend` applies a Seatbelt profile with `sandbox_init` in a trusted
launcher, then executes the workload. It needs no privileges, no daemon and no
dependency outside the standard library.

!!! warning "Shared host kernel and user"
    Workloads run as the calling user and share the host kernel; kernel exploits are
    out of scope, and the host is trusted. Seatbelt profiles and `sandbox_init` are
    private, undocumented Apple interfaces, so discovery re-verifies every denial
    on each host instead of trusting the macOS version. Status: implemented; verified
    live on macOS 15 and 26, Apple silicon and Intel (see
    [tested platforms](../reference/tested-platforms.md)).

### Configuration

| Parameter | Default | Meaning |
| --- | --- | --- |
| `read_only_paths` | `/usr`, `/bin`, `/sbin`, `/System`, `/Library/Apple`, `/private/etc`, `/private/var/db/dyld`, `/private/var/select` | Absolute host paths that workloads may read and execute from; missing paths are skipped |
| `state_directory` | `None` | Absolute parent for scratch directories and workspaces; `None` uses the system temporary directory. It must not overlap a read-only path |
| `startup_timeout` | `15.0` | Seconds allowed for the launcher to apply the profile |
| `helper_interpreter` | `None` | Python that runs the launcher; `None` uses `sys.executable` |

To run Python workloads, add the interpreter's installation prefix, such as
`os.path.realpath(sys.base_prefix)`, to `read_only_paths`.

### Example

```python
import asyncio
import os
import sys

from isolattice import (
    ExecutionRequest,
    MacOSSeatbeltBackend,
    MacOSSeatbeltBackendConfiguration,
    Sandbox,
    SandboxConfiguration,
    SandboxCreateRequest,
    SandboxPolicy,
)
from isolattice.backends.macos import DEFAULT_READ_ONLY_PATHS

PREFIX = os.path.realpath(sys.base_prefix)
PYTHON = os.path.realpath(getattr(sys, "_base_executable", sys.executable))


async def main() -> None:
    backend = MacOSSeatbeltBackend(
        MacOSSeatbeltBackendConfiguration(read_only_paths=(*DEFAULT_READ_ONLY_PATHS, PREFIX))
    )
    async with Sandbox(SandboxConfiguration(backend=backend)) as sandbox:
        async with await sandbox.create(
            SandboxCreateRequest(policy=SandboxPolicy(workspace=True))
        ) as instance:
            result = await instance.run(
                ExecutionRequest(
                    argv=(PYTHON, "-I", "-c", "print(2 + 2)"),
                    cwd="/workspace",
                )
            )
            print(result.stdout.decode(), end="")  # 4


asyncio.run(main())
```

### Enforced configuration

For each execution the launcher forks one child, records its PID and start time,
and in the child changes to the working directory, applies the profile and executes
the workload. The profile:

- denies everything by default;
- allows reading and executing only the configured read-only paths, and reading the
  metadata of their ancestor directories;
- allows reading and writing only the execution's scratch directory (`TMPDIR`) and the
  instance workspace;
- allows `/dev/null`, `/dev/random`, `/dev/urandom` and `/dev/zero`, and reading a
  fixed list of hardware and kernel-version sysctls, but not the process table;
- denies process creation (`fork`, `posix_spawn`), every network operation, Mach and
  IPC services, and signalling or inspecting any other process.

The workload does not inherit the host environment: it receives only explicit values,
a default `PATH` and `TMPDIR`. A request with `cwd` `/workspace` (or below it) runs in
the instance workspace; any other `cwd` maps into the execution's scratch directory.
Workloads see real host paths, so use paths relative to the working directory.

Because the workload cannot create processes, every execution is exactly one process.
The launcher supervises it with `kqueue`: it forwards a graceful stop as `SIGTERM`,
turns a forced stop into `SIGKILL`, reaps the workload and exits with its status. A
pipe from the calling process acts as a lifeline, so if the caller dies for any reason,
the launcher kills the workload. If the launcher itself is killed, termination finds
the workload by its PID and start time and kills it only while both still match.

Discovery and preparation apply the profile in a probe process. The probe checks that
`fork`, `posix_spawn`, a loopback connection, writing and reading outside the
sandbox, hard-linking a protected file and signalling the launcher are all denied,
and that writing inside the scratch directory works. If any check fails, the backend
reports itself unavailable.

`prepare` rejects `network` other than `NONE`, `read_only_root=False`, and any
`memory_bytes`, `cpu_cores`, `scratch_bytes` or `instance_budget`. Executables must
lie under the read-only paths. Workspace files cannot be executed directly, but an
interpreter can run them as scripts.

`SandboxInstance.snapshot(SnapshotRequest(key))` and `Sandbox.create(SandboxCreateRequest(workspace_snapshot=key))` save and
restore the workspace; see [snapshots](../guides/snapshots.md).

### Capabilities

| Capability | Reported state | Reason |
| --- | --- | --- |
| `FILESYSTEM_ISOLATION` | SUPPORTED | Deny-default profile; reads only under the read-only paths, writes only to scratch and the workspace |
| `NETWORK_ISOLATION` | SUPPORTED | Every network operation is denied |
| `NETWORK_ALLOWLIST` | UNSUPPORTED | Seatbelt network filters match only any host or localhost |
| `PROCESS_ISOLATION` | LIMITED | No process creation, signals or Mach services, but the same user and host process namespace |
| `VERIFIED_TERMINATION` | SUPPORTED | One process, identified by PID and start time, reaped by its launcher |
| `ENVIRONMENT_ISOLATION` | SUPPORTED | Only explicit values, `PATH` and `TMPDIR` |
| `RESOURCE_LIMITS` | LIMITED | Only the process count is bounded |
| `PROCESS_LIMIT` | SUPPORTED | Process creation is denied, so every execution is one process |
| `SNAPSHOTS`, `WORKSPACE` | SUPPORTED | Cold tar snapshots of a private host directory |
| `MEMORY_LIMIT`, `CPU_LIMIT`, `DISK_LIMIT`, `INSTANCE_LIMITS` | UNSUPPORTED | macOS offers no enforceable unprivileged quota |
| `CHECKPOINTS` | UNSUPPORTED | macOS has no process checkpoint/restore facility |
| `PAUSE` | UNSUPPORTED | No atomic process-tree freezer; `SIGSTOP` races with forking descendants |
| `RESOURCE_MONITORING` | UNSUPPORTED | No resource accounting group for the boundary |

SUPPORTED here is evidence from the probe on this host, not a qualification for hostile
code.

### Limitations

- Workloads run as the calling user and share the host kernel.
- The read-only paths, the names of their ancestor directories, the root directory
  listing, the host name and hardware sysctls are visible.
- Workloads cannot create processes, so a shell can run only built-ins and exec one
  command; there are no pipelines or command substitution.
- User and group lookups and other Mach services are unavailable.
- Only `network=NetworkAccess.NONE`; memory, CPU, disk and instance budgets are not
  enforced.

### Live testing

[test_macos_backend.py](https://github.com/smuniharish/isolattice/blob/main/tests/integration/test_macos_backend.py)
runs automatically on macOS. CI runs it on macOS 15 and 26, Apple silicon and Intel,
covering commands, exit codes and signals, stdin and the environment, filesystem,
network, process and signal denials, executable checks, timeouts, graceful and forced
termination, an orphaned workload, a crashed caller, workspace snapshots and policy
rejection. See also the
[example](https://github.com/smuniharish/isolattice/blob/main/examples/08-native-backends/macos_seatbelt.py).

## Related

- [Native sandboxing compared with Isolattice](../comparisons/native-sandboxing-vs-isolattice.md)
- [Process containment](../architecture/10-process-containment.md)
- [Platform limitations](../security/platform-limitations.md)
- [Apple App Sandbox](https://developer.apple.com/documentation/security/app-sandbox)
