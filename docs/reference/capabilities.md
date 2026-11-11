# Capabilities reference

A `Capability` names a guarantee; a backend reports a `CapabilityState` for each one
in `BackendReport.capabilities`, with a `CapabilityEvidence.detail` string explaining
why. Read the live report with `await sandbox.discover()`; the tables below summarize
what each built-in backend can report on a correctly configured host.

Every capability state is bounded by the backend's threat model: container,
namespace and AppContainer backends share the host or node kernel, and the
Windows Job Object backend is not a security boundary. See the
[capability model](../concepts/capability-model.md)
and the [models API](../api/models.md).

## States

| State | Meaning | Can be required? |
| --- | --- | --- |
| `SUPPORTED` | Enforced on this host, with probed evidence | yes |
| `LIMITED` | Partly enforced; `detail` names the gap | no (except `CHECKPOINTS` on Podman) |
| `UNSUPPORTED` | Not enforced on this host | no |

Listing a capability in `SandboxPolicy.required_capabilities` makes `Sandbox.create()`
raise `SandboxCapabilityError` unless the backend reports it SUPPORTED. Podman accepts a
required `CHECKPOINTS` at LIMITED because it then runs a live CRIU probe.

## Capabilities

| Capability | Value | Guarantee | Policy setting it needs when required |
| --- | --- | --- | --- |
| `FILESYSTEM_ISOLATION` | `filesystem_isolation` | The workload sees only an intended filesystem view | - |
| `NETWORK_ISOLATION` | `network_isolation` | No external network | `network=NONE` |
| `NETWORK_ALLOWLIST` | `network_allowlist` | CIDR/protocol/port egress restrictions | `network=ALLOWLIST` and `egress_allowlist` |
| `PROCESS_ISOLATION` | `process_isolation` | Host processes are invisible and unreachable | - |
| `VERIFIED_TERMINATION` | `verified_termination` | Emptiness and release of the boundary are observed | - |
| `ENVIRONMENT_ISOLATION` | `environment_isolation` | The host environment is not inherited | - |
| `RESOURCE_LIMITS` | `resource_limits` | Resource budgets in general | - |
| `MEMORY_LIMIT` | `memory_limit` | Per-execution memory cap | `memory_bytes` |
| `CPU_LIMIT` | `cpu_limit` | Per-execution CPU quota | `cpu_cores` |
| `PROCESS_LIMIT` | `process_limit` | Per-execution process count | `process_limit` |
| `SNAPSHOTS` | `snapshots` | Workspace or container snapshots | `workspace=True` or `read_only_root=False` |
| `CHECKPOINTS` | `checkpoints` | CRIU checkpoint and restore | - |
| `INSTANCE_LIMITS` | `instance_limits` | One budget shared by an instance | `instance_budget` |
| `DISK_LIMIT` | `disk_limit` | Size cap on `/tmp` scratch or the workspace | `scratch_bytes` or `workspace_bytes` |
| `WORKSPACE` | `workspace` | Persistent per-instance workspace | `workspace=True` |
| `PAUSE` | `pause` | A running execution can be frozen and resumed | - |
| `BIND_MOUNTS` | `bind_mounts` | Host paths are mounted with verified options | `mounts` (added automatically) |
| `RESOURCE_MONITORING` | `resource_monitoring` | `ExecutionHandle.usage()` reads the boundary's resource usage | - |

Requiring `SNAPSHOTS`, `INSTANCE_LIMITS`, `DISK_LIMIT`, `WORKSPACE` or `BIND_MOUNTS`
without its setting raises `ValueError` when the `SandboxPolicy` is constructed. Requiring
`MEMORY_LIMIT`, `CPU_LIMIT` or `PROCESS_LIMIT` without its budget is rejected by
`Sandbox.create()`.

## Backend matrix

S = SUPPORTED, L = LIMITED, U = UNSUPPORTED. Budget rows assume the controllers or
engine features listed in the notes.

| Capability | Linux namespaces | Windows Job | Windows AppContainer | Podman | Docker API | Kubernetes |
| --- | --- | --- | --- | --- | --- | --- |
| `FILESYSTEM_ISOLATION` | S | U (L with `restricted_token`) | L | L | L | L |
| `NETWORK_ISOLATION` | S | U | S | L | L | L with probe image; otherwise U |
| `NETWORK_ALLOWLIST` | U | U | U | U | U | S with probe image; otherwise U |
| `PROCESS_ISOLATION` | S | U (L with `restricted_token`) | L | L | L | L |
| `VERIFIED_TERMINATION` | S | L | L | L | L | L |
| `ENVIRONMENT_ISOLATION` | S | L | L | L | L | L |
| `RESOURCE_LIMITS` | S | L | L | L | L | L |
| `MEMORY_LIMIT` | S | S | S | S | S | S |
| `CPU_LIMIT` | S | S | S | S | S | S |
| `PROCESS_LIMIT` | S | S | S | S | S | U |
| `SNAPSHOTS` | S | U | S | S | S | U |
| `CHECKPOINTS` | U | U | U | L (rootful) | U | U |
| `INSTANCE_LIMITS` | S | U | S | S (rootful) | U | U |
| `DISK_LIMIT` | S | U | U | S | L | L |
| `WORKSPACE` | S | U | S | S | S | S with `workspace_bytes` |
| `PAUSE` | S | U | U | S | S | U |
| `BIND_MOUNTS` | U | U | U | S | U | U |
| `RESOURCE_MONITORING` | S | S | S | S (cgroup v2) | U | U |

Notes:

- **Linux namespaces:** budget and instance-limit rows need delegated cgroup v2
  controllers below `cgroup_root`; `RESOURCE_LIMITS` is U without any.
- **Podman:** `MEMORY_LIMIT`, `CPU_LIMIT` and `PROCESS_LIMIT` need the matching
  delegated controller on cgroup v2. `CHECKPOINTS` and `INSTANCE_LIMITS` are U on
  rootless engines. `PAUSE` needs cgroup v2 or a rootful engine. `NETWORK_ISOLATION`
  stays L with `network=ENABLED`, which allows unrestricted egress.
- **Docker API:** budget rows and rootless `PAUSE` need cgroup v2. `SNAPSHOTS` is L
  rootless on cgroup v1 (no root snapshots). `WORKSPACE` and `SNAPSHOTS` are U on
  Podman's Docker-compatible API.
- **Kubernetes:** network restrictions require a dedicated namespace, enforcing CNI
  and `network_probe_image`; execution starts only after the canary observes denial.
  Cluster-scoped policy and CNI/NAT semantics remain trusted.
- An unavailable backend reports every capability as U.

Per-backend evidence details are on the [Linux](../backends/linux.md),
[Windows](../backends/windows.md), [Podman](../backends/podman.md),
[Docker](../backends/docker.md), [Kubernetes](../backends/kubernetes.md) and
[macOS](../backends/macos.md) pages. A [remote service](../backends/remote.md) reports the
server backend's capabilities with snapshots, pause and bind mounts unsupported,
and
`RemoteBackend` reports the weakest state across its endpoints.

## Example

```python
from isolattice import Capability, CapabilityState, Sandbox


async def supported(sandbox: Sandbox) -> list[Capability]:
    (report,) = await sandbox.discover()
    return [
        capability
        for capability, evidence in report.capabilities.items()
        if evidence.state is CapabilityState.SUPPORTED
    ]
```
