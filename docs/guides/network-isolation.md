# Network isolation

Isolattice expresses network access with one field, `SandboxPolicy.network`, set to a
`NetworkAccess` value. Each backend accepts only the value it can actually provide.

!!! warning "Shared-kernel backends"
    Container, namespace and AppContainer backends share the host or node kernel,
    so kernel and engine exploits are out of scope. Kubernetes destination
    filtering trusts the CNI and cluster policy administration.

## Values

| Value | Meaning |
| --- | --- |
| `NetworkAccess.NONE` (default) | The workload gets no external network. A private loopback may remain. |
| `NetworkAccess.ENABLED` | The workload uses the network the backend provides, unfiltered. |
| `NetworkAccess.ALLOWLIST` | CIDR/protocol/port egress rules in `egress_allowlist`; Kubernetes only, with a probe image. |

## Per-backend support

| Backend | Accepted value | `NETWORK_ISOLATION` | How |
| --- | --- | --- | --- |
| Linux namespaces | `NONE` | SUPPORTED | A new network namespace with only loopback |
| Windows Job Object | `ENABLED` | UNSUPPORTED | Job Objects do not restrict network access |
| Windows AppContainer | `NONE` | SUPPORTED | No network capability SIDs are granted |
| Podman | `NONE`, `ENABLED` | LIMITED | `--network none`, or an explicit `pasta`, `slirp4netns` (rootless) or `bridge` (rootful) network; the mode and the absence of published ports are verified by container inspection |
| Docker API | `NONE` | LIMITED | `--network none`, verified by container inspection |
| Kubernetes | `ENABLED`; also `NONE`, `ALLOWLIST` with probe image | LIMITED with probe image; otherwise UNSUPPORTED | Owned NetworkPolicy and in-Pod canary; CNI is trusted |

A mismatched value raises `SandboxCapabilityError` from `Sandbox.create()`. Nothing
falls back to a weaker mode.

## Require isolation explicitly

Require `Capability.NETWORK_ISOLATION` when your workload must not reach the
network. The backend then refuses to prepare unless its evidence is SUPPORTED on this
host:

```python
from isolattice import Capability, NetworkAccess, SandboxPolicy

offline = SandboxPolicy(
    network=NetworkAccess.NONE,
    required_capabilities=(Capability.NETWORK_ISOLATION,),
)
```

With this policy only the Linux namespace and AppContainer backends can prepare a
sandbox. Podman and Docker report LIMITED evidence, so they reject the requirement
even though they disable networking.

## Check the evidence before creating

`Sandbox.discover()` returns one `BackendReport` with evidence per capability:

```python
from isolattice import Capability, Sandbox


async def describe_network(sandbox: Sandbox) -> None:
    (report,) = await sandbox.discover()
    evidence = report.capabilities[Capability.NETWORK_ISOLATION]
    print(report.name, evidence.state.value, evidence.detail)
```

## Enabling the network

The Windows Job Object backend, and Kubernetes without `network_probe_image`,
require explicitly enabled networking. Podman accepts it as an opt-in:

```python
from isolattice import NetworkAccess, SandboxPolicy

policy = SandboxPolicy(network=NetworkAccess.ENABLED)
```

On Podman, `ENABLED` attaches the engine's user-mode network (`pasta` or
`slirp4netns`, as reported by `podman info`) on a rootless engine, or `bridge` on
an explicitly allowed rootful engine. Outbound traffic is unrestricted, including
services reachable from the engine host. Inbound traffic is denied: no ports are
published, and the container is refused before start if inspection shows any port
binding. `ENABLED` cannot be combined with checkpoints. The
[mounts and network example](https://github.com/smuniharish/isolattice/blob/main/examples/03-security/podman_mounts_network.py)
shows both modes.

## Egress proxies

`egress_proxy` exports `HTTP_PROXY`, `HTTPS_PROXY` and `ALL_PROXY` (and their
lowercase forms) into every execution. It is accepted only with
`network=ALLOWLIST` and a TCP rule that covers the proxy, so direct egress stays
denied by the allowlist and the proxy is the only permitted route. A request that
sets a different value for any of those variables is refused. The proxy itself
and its access rules are yours to operate; Isolattice does not inspect proxied
traffic.

```python
from isolattice import EgressRule, NetworkAccess, SandboxPolicy

policy = SandboxPolicy(
    network=NetworkAccess.ALLOWLIST,
    egress_allowlist=(EgressRule("10.0.0.5/32", ports=(3128,)),),
    egress_proxy="http://10.0.0.5:3128",
)
```

## Kubernetes allowlists

Configure `KubernetesBackendConfiguration(network_probe_image=...)` with a node-local image
providing `/bin/sh` and `nc`, then pass CIDR rules:

```python
from isolattice import EgressRule, NetworkAccess, SandboxPolicy, TransportProtocol

policy = SandboxPolicy(
    network=NetworkAccess.ALLOWLIST,
    egress_allowlist=(EgressRule("1.1.1.1/32", ports=(443,), protocol=TransportProtocol.TCP),),
)
```

Isolattice denies ingress and permits only the listed egress destinations. Empty
ports mean every port of the specified protocol. DNS is not implicitly allowed,
and hostnames are not resolved. A probe must observe the API service reachable
before the policy and denied afterwards before workload release.

Use a dedicated namespace; matching foreign policies are rejected because allow
rules are additive. The CNI, namespace writers and cluster-scoped policy remain
trusted. The canary does not prove every destination/protocol is filtered, so
deny-all evidence is LIMITED. See the [backend limitations](../backends/kubernetes.md#limitations)
and [Kubernetes integration](kubernetes-integration.md).

## Related pages

- [Filesystem isolation](filesystem-isolation.md)
- [Capability reference](../reference/capabilities.md)
- [Capability model](../concepts/capability-model.md)
