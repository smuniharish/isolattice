# Kubernetes backend

`KubernetesBackend` runs each execution as one owned Pod in one explicit namespace,
driven through `kubectl`. It applies container memory and CPU limits and a size-capped
`/tmp`, verifies them from inside the Pod before the workload starts, and deletes the Pod
by UID. Optional NetworkPolicy enforcement restricts networking, and an optional owned
PersistentVolumeClaim gives each instance a `/workspace` shared by its Pods. There are no
snapshots, checkpoints, process limits or instance budgets.

!!! warning "Shared node kernel"
    Pods share the node kernel; kernel, runtime or cluster exploits are out of
    scope, and the cluster, nodes, CNI and images are trusted. Without
    `network_probe_image`, policies must set `network=NetworkAccess.ENABLED`.
    Status: implemented; verified live on kind.

## Requirements

- The `kubectl` CLI on `PATH`, or passed as `executable=`.
- A kubeconfig, context and `Active` namespace you are allowed to create Pods in.
- An image already on the node that provides a POSIX `/bin/sh`. Pods use
  `imagePullPolicy: Never`.
- cgroup v2 on the node for verified memory and CPU limits.

## Configuration

| Parameter | Default | Meaning |
| --- | --- | --- |
| `kubeconfig` | required | Kubeconfig path passed to every `kubectl` call |
| `context` | required | Context name; the current context is never used |
| `namespace` | required | DNS-1123 namespace that must be `Active` |
| `image` | required | Image present on the node |
| `executable` | `None` | Path to `kubectl`; `None` searches `PATH` |
| `command_timeout` | `15.0` | Seconds allowed for each control command |
| `startup_timeout` | `60.0` | Seconds allowed for a Pod to start |
| `network_probe_image` | `None` | Node-local image providing `/bin/sh` and `nc`; required for `NONE` and `ALLOWLIST` |
| `service_account` | `None` | Existing ServiceAccount the Pods run as; its token is never mounted |
| `node_selector` | `{}` | Node labels every Pod must be scheduled onto |
| `workload` | `"pod"` | `"job"` runs each execution as a single-attempt `batch/v1` Job (API server 1.27+) |
| `workspace_bytes` | `None` | Size of the owned PersistentVolumeClaim that enables `workspace=True` |
| `workspace_storage_class` | `None` | StorageClass of that claim; `None` uses the namespace default |
| `runner` | `None` | [`CommandRunner`](../guides/custom-integrations.md#custom-command-runner) that starts CLI processes |

## Example

```python
import asyncio

from isolattice import (
    ExecutionRequest,
    KubernetesBackend,
    KubernetesBackendConfiguration,
    NetworkAccess,
    Sandbox,
    SandboxConfiguration,
    SandboxCreateRequest,
    SandboxPolicy,
)


async def main() -> None:
    backend = KubernetesBackend(
        KubernetesBackendConfiguration(
            kubeconfig="/home/me/.kube/kind-isolattice",
            context="kind-isolattice",
            namespace="isolattice-test",
            image="docker.io/library/alpine:3.22",
        )
    )
    policy = SandboxPolicy(
        network=NetworkAccess.ENABLED,
        memory_bytes=64 * 1024**2,
    )
    async with Sandbox(SandboxConfiguration(backend=backend)) as sandbox:
        async with await sandbox.create(SandboxCreateRequest(policy=policy)) as instance:
            result = await instance.run(ExecutionRequest(argv=("/bin/sh", "-c", "id -u")))
            print(result.stdout.decode(), end="")


asyncio.run(main())
```

## Enforced configuration

Pods disable service links and service-account token mounting and run as UID 65534
with every capability dropped, `allowPrivilegeEscalation: false`, the `RuntimeDefault`
seccomp profile, a read-only root and a memory-backed `emptyDir` at `/tmp`. After
admission the Pod spec is inspected; a shell prelude then reads capabilities,
`NoNewPrivs`, seccomp mode, UID, `memory.max`, `cpu.max` and the `/tmp` size before
executing argv. Any mismatch fails closed and deletes the Pod.

Without `network_probe_image`, `prepare` rejects `network` other than `ENABLED`.
It also rejects `read_only_root=False`, `instance_budget`, `process_limit`, and
`workspace=True` unless `workspace_bytes` is configured. Termination deletes the Pod
with a UID precondition, so a recreated Pod with the same name is never touched, and
succeeds only when the API server no longer reports that UID. The grace period is
`ceil(TerminationPolicy.graceful_timeout)` seconds (at least 1).

## Capabilities

| Capability | Reported state | Reason |
| --- | --- | --- |
| `MEMORY_LIMIT`, `CPU_LIMIT` | SUPPORTED | Read from the workload cgroup before exec |
| `RESOURCE_LIMITS` | LIMITED | Per-container memory and CPU only |
| `FILESYSTEM_ISOLATION` | LIMITED | The kubelet adds a writable `/dev/termination-log`, `/dev/shm` and `/etc/hosts` |
| `PROCESS_ISOLATION` | LIMITED | Private PID namespace; cluster components are trusted |
| `VERIFIED_TERMINATION` | LIMITED | API absence after UID-preconditioned deletion; the kubelet and runtime are trusted |
| `ENVIRONMENT_ISOLATION` | LIMITED | Image environment, `HOSTNAME` and `KUBERNETES_SERVICE_*` remain |
| `DISK_LIMIT` | LIMITED | `/tmp` is capped; `/dev/termination-log` is not |
| `NETWORK_ISOLATION` | LIMITED with probe image; otherwise UNSUPPORTED | In-Pod canary verifies deny-all activation; CNI is trusted for other traffic |
| `NETWORK_ALLOWLIST` | SUPPORTED with probe image; otherwise UNSUPPORTED | Owned CIDR/protocol/port NetworkPolicy, validated after admission and gated by an in-Pod probe |
| `PROCESS_LIMIT` | UNSUPPORTED | Kubernetes only has a node-wide per-Pod PID limit |
| `WORKSPACE` | SUPPORTED with `workspace_bytes`; otherwise UNSUPPORTED | Owned PersistentVolumeClaim validated after admission, mounted in every Pod and deleted by UID on close |
| `SNAPSHOTS`, `CHECKPOINTS` | UNSUPPORTED | Not implemented for Kubernetes |
| `PAUSE` | UNSUPPORTED | Kubernetes has no Pod pause operation |
| `INSTANCE_LIMITS` | UNSUPPORTED | Pods of one sandbox share no aggregate cgroup |
| `RESOURCE_MONITORING` | UNSUPPORTED | The optional metrics API is not read |

## NetworkPolicy enforcement

Configure `network_probe_image` with a trusted, already-local image such as Alpine.
The namespace must be dedicated to Isolattice. For `NONE` or `ALLOWLIST`, an init
container first proves the Kubernetes API service is reachable. Isolattice creates
an owned ingress-deny and egress-restricting NetworkPolicy, validates its admitted
specification, and requires three consecutive denied connections before releasing
the workload. An unenforcing CNI, unavailable canary, admission mutation or matching
foreign NetworkPolicy causes startup to fail closed. Policy programming is part of
startup, not the execution timeout.

```python
from isolattice import EgressRule, NetworkAccess, SandboxPolicy

policy = SandboxPolicy(
    network=NetworkAccess.ALLOWLIST,
    egress_allowlist=(EgressRule("1.1.1.1/32", ports=(443,)),),
)
```

Rules accept canonical IPv4/IPv6 CIDRs, numeric ports and TCP, UDP or SCTP.
An empty port tuple permits all ports of that protocol, not every protocol.
Hostnames are not resolved. DNS must be explicitly permitted if needed.
Each policy has an owner reference to the Pod UID as a garbage-collection backstop.
After Pod deletion is confirmed, Isolattice also deletes the owned policy with its
own UID precondition and confirms its absence before reporting resource release.
An uncertain create is reconciled by execution labels and Pod owner UID.

## Persistent workspaces

`workspace_bytes` makes `workspace=True` available. Creating such an instance
creates one PersistentVolumeClaim named `isolattice-<sandbox_id>-workspace`, labelled
with the sandbox owner, requesting `ReadWriteOnce`, `volumeMode: Filesystem`, that
size and `workspace_storage_class` (or the namespace default). The admitted claim
must keep those settings and carry no data source, selector or pre-bound volume;
otherwise creation fails closed and cleanup is attempted only with a verified
original UID and owner label.

Every Pod (or Job Pod) of the instance mounts exactly that claim at `/workspace`
and runs with `fsGroup: 65534` and `fsGroupChangePolicy: OnRootMismatch`, so drivers
that honour `fsGroup` make it writable by the workload. Admission that changes the
volume, its mount or the group fails closed. Closing the instance deletes the claim
with a UID precondition after every Pod is gone and waits, within
`startup_timeout`, until the API server no longer reports it. If creation was
possibly accepted but its original UID was not returned, cleanup leaves any
same-named claim untouched and reports an unresolved result. A UID mismatch also
fails verification rather than treating a replacement as released.

```python
backend = KubernetesBackend(
    KubernetesBackendConfiguration(
        kubeconfig="/etc/isolattice/operator.kubeconfig",
        context="isolattice-operator",
        namespace="isolattice",
        image="docker.io/library/alpine:3.22",
        workspace_bytes=1024**3,
        workspace_storage_class="standard",
    )
)
policy = SandboxPolicy(network=NetworkAccess.ENABLED, workspace=True)
```

The StorageClass and CSI driver are trusted. Whether the size is enforced, whether
data survives node loss, and whether the bound PersistentVolume is deleted
(`reclaimPolicy: Delete`) or retained are their decisions, so `DISK_LIMIT` cannot be
required together with a workspace. `ReadWriteOnce` binds the volume to one node, so
all Pods of an instance are scheduled there. Snapshots of the workspace are not
implemented.

## Placement, identity and recovery

`service_account` names an existing ServiceAccount; discovery reports the backend
unavailable when it is missing. The token stays unmounted
(`automountServiceAccountToken: false`), so the account selects only
admission-time attributes such as image pull secrets and Pod Security exemptions,
and gives the workload no API credentials. `node_selector` pins Pods to nodes
with matching labels; an unsatisfiable selector fails closed at
`startup_timeout`. After admission, the backend requires the Pod's
`serviceAccountName` to match the configured account (or `default`) and every
configured selector entry to be present. Admission may add constraints but not
remove them.

```python
backend = KubernetesBackend(
    KubernetesBackendConfiguration(
        kubeconfig="/etc/isolattice/operator.kubeconfig",
        context="isolattice-operator",
        namespace="isolattice",
        image="docker.io/library/alpine:3.22",
        service_account="sandbox-runner",
        node_selector={"isolattice.io/pool": "sandbox"},
    )
)
```

## Jobs

`workload="job"` wraps the same verified Pod template in a `batch/v1` Job with
`backoffLimit: 0`, `completions: 1` and `parallelism: 1`, so a failed or deleted
Pod is never retried or replaced without its attached client. After admission
the backend rejects a Job whose retry, completion, suspension, selector,
`podFailurePolicy` or `successPolicy` settings differ, then waits within
`startup_timeout` for exactly one Pod carrying the Job's
`batch.kubernetes.io/controller-uid` label and a single controller owner
reference to the Job UID. That Pod is validated exactly like a standalone Pod;
with a network probe, only the controller's identity labels may be added.

Termination deletes the Job by UID with `propagationPolicy: Foreground` before
each owned Pod by UID, and succeeds only when the API server reports neither.
NetworkPolicies are owned by the Job. Discovery requires API server 1.27 or newer,
which labels Job Pods with their controller UID. Each execution is still one Job
and one Pod; parallel or indexed Jobs, retries and CronJobs are not provided.

```python
backend = KubernetesBackend(
    KubernetesBackendConfiguration(
        kubeconfig="/etc/isolattice/operator.kubeconfig",
        context="isolattice-operator",
        namespace="isolattice",
        image="docker.io/library/alpine:3.22",
        workload="job",
    )
)
```

### Least-privilege operator

[deploy/kubernetes/operator-rbac.yaml](https://github.com/smuniharish/isolattice/blob/main/deploy/kubernetes/operator-rbac.yaml)
defines the identity Isolattice itself should use. Replace
`ISOLATTICE_NAMESPACE`, apply it, and build a kubeconfig from a token issued with
`kubectl create token isolattice-operator`. It grants only Pod and Job create,
get, list and delete, attach, log reads, ServiceAccount reads, owned
NetworkPolicy management in the one namespace, and `get` on that namespace. The
Job rule is only needed with `workload="job"`, and the PersistentVolumeClaim rule
only with `workspace_bytes`. It grants no
Secret access and nothing in other namespaces. CI runs the live suite with this
identity and asserts that both restrictions hold.
Use a dedicated namespace and restrict other principals from creating, relabelling,
replacing or deleting Isolattice Pods, Jobs, NetworkPolicies and claims. The
operator role is namespace-scoped, not cluster-admin. This restriction is essential
because labels are mutable and recovery trusts them to find unrecorded resources.

### Orphan recovery

`await backend.reconcile(ReconciliationRequest(sandbox_id, termination_policy))` lists the namespace's Pods
labelled as owned by that sandbox and deletes, by UID, each one whose name matches
its execution label. In Job mode, owned Jobs are released first, together with
their Pods, before any remaining standalone Pods. A backend configured with
`workspace_bytes` then releases the sandbox's owner-labelled workspace claim by UID.
The claim UID observed in the listing is used as the deletion precondition, so a
replacement after that listing is not deleted. Pods and claims whose ownership it
cannot prove are left in place and reported in a combined `SandboxBackendError`.

The remote server recovers from its journal instead. During preparation it
journals the namespace UID, a claim intent before the create request and the claim
with its UID afterwards; each execution then journals its Pod or Job and
NetworkPolicy identities. Recovery checks
the namespace, owner label and resource type, and deletes the claim only with the
original UID as the precondition, so a same-name replacement is refused. A claim
intent without its UID, an unrecorded owned resource or a failed inspection leaves
everything in place and the session unreconciled; see
[recovering unreconciled sessions](../guides/remote-execution.md#recover-unreconciled-sessions).

## Limitations

- NetworkPolicy enforcement depends on the trusted CNI. The canary tests one TCP
  destination, not every rule or protocol. The kindnet configuration was exercised
  live; other CNIs and production clusters are not qualified by that test.
- Cluster-scoped and CNI-specific policies (including AdminNetworkPolicy, Calico
  GlobalNetworkPolicy and Cilium clusterwide policies) are trusted not to override
  restrictions. Namespace policy writers and admission controllers are trusted;
  do not change policies or Pod labels during execution.
- `ipBlock` behavior for Pod and Service destinations depends on CNI/NAT handling.
  An allowlist including the API canary endpoint fails closed because the probe
  cannot observe denial. Ingress is denied in both restricted network modes.
- Each execution is a separate Pod (or single-attempt Job); only the optional
  workspace claim persists between executions, and only until the instance closes.
- Workspace capacity, durability and volume reclamation depend on the trusted
  StorageClass and CSI driver; only the local-path provisioner on kind is tested.
- Mutating admission must preserve the restricted Pod's labels and network probe;
  extra labels could select additive policies and are rejected.
- The control plane, node, image and admission chain are trusted. API absence does not
  prove a lost node stopped the process.
- Workload output stays in node container logs until the Pod is deleted.
- Environment values and command arguments are visible to namespace readers.
- Isolattice does not create ServiceAccounts or RBAC objects; apply them yourself.
- Job mode trusts the Job controller not to create a Pod after the Job's
  foreground deletion is confirmed.

## Live testing

[test_kubernetes_backend.py](https://github.com/smuniharish/isolattice/blob/main/tests/integration/test_kubernetes_backend.py)
uses the `kubernetes` marker and skips unless `ISOLATTICE_TEST_KUBERNETES_KUBECONFIG`,
`ISOLATTICE_TEST_KUBERNETES_CONTEXT`, `ISOLATTICE_TEST_KUBERNETES_NAMESPACE` and
`ISOLATTICE_TEST_KUBERNETES_IMAGE` are set. `ISOLATTICE_TEST_KUBERNETES_EXECUTABLE` is
optional. `ISOLATTICE_TEST_KUBERNETES_OPERATOR_KUBECONFIG` and
`ISOLATTICE_TEST_KUBERNETES_OPERATOR_CONTEXT` select the least-privilege operator
identity, and `ISOLATTICE_TEST_KUBERNETES_MULTINODE=1` enables node-pinning tests.
See [conftest.py](https://github.com/smuniharish/isolattice/blob/main/tests/conftest.py).

```sh
uv run pytest -m kubernetes
```

The suite, including Job mode, and the
[examples](https://github.com/smuniharish/isolattice/tree/main/examples/10-kubernetes)
run in CI on a local three-node kind cluster (one control plane, two workers),
not a production cluster.

## Related

- [Kubernetes integration guide](../guides/kubernetes-integration.md)
- [Kubernetes compared with Isolattice](../comparisons/kubernetes-vs-isolattice.md)
- [Network isolation](../guides/network-isolation.md)
- [Container backend architecture](../architecture/16-container-backend-architecture.md)
