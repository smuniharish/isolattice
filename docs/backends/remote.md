# Remote execution

There are two ways to run workloads on another machine: point a container backend at
a remote engine, or serve any backend through the Isolattice remote service.

## Remote engines

The container backends drive an engine client, and that client can reach an engine
on another machine:

| Backend | Remote target |
| --- | --- |
| [Podman](podman.md) | A named `ssh://` Podman connection |
| [Docker API](docker.md) | A remote Docker host |
| [Kubernetes](kubernetes.md) | Any cluster in a kubeconfig context |

CI runs the Podman suite through an `ssh://` connection on every push (see
[tested platforms](../reference/tested-platforms.md)). The policy, capability checks
and verified termination work the same as for a local engine, and Isolattice removes
only resources labelled as its own.

```bash
podman system connection add --identity ~/.ssh/id_ed25519 build-host \
    ssh://builder@build-host.example:22/run/user/1000/podman/podman.sock
```

```python
from isolattice import PodmanBackend, PodmanBackendConfiguration

backend = PodmanBackend(
    PodmanBackendConfiguration(connection="build-host", image="docker.io/library/alpine:3.22")
)
```

The Isolattice runtime and its termination verification stay on the client host. If
that host disappears, cleanup depends on the engine (for example the Kubernetes
`activeDeadlineSeconds` backstop) and on operator reconciliation by label.

## Isolattice remote service

The `remote` extra adds `isolattice.remote`; see
[installation](../getting-started/installation.md). A `RemoteServer` runs on the
engine host and serves one backend; clients use `RemoteBackend` like any other
backend.

| | Remote engine | Remote service |
| --- | --- | --- |
| Who verifies termination | The client host | The server, next to the engine |
| Client disappears | Engine backstop and label reconciliation | Server lease expiry terminates the session |
| Server or engine host restarts | Not applicable | Journal-driven reconciliation of owned sessions |
| Authentication | The engine's own (SSH, TLS, kubeconfig) | Bearer token per owner, optional mTLS |
| Several hosts | One backend per host | One `RemoteBackend` across endpoints, with least-loaded, priority, round-robin or lowest-latency placement |
| Snapshots and pause | Supported where the backend supports them | Not carried by the protocol |
| Checkpoints and `usage()` | Supported where the backend supports them | Carried; checkpoints are bounded at 16 GiB and can move a workload between servers |

```python
from isolattice.remote import RemoteBackend, RemoteBackendConfiguration, RemoteEndpoint

backend = RemoteBackend(
    RemoteBackendConfiguration(
        [
            RemoteEndpoint("https://runner-a.example:8443", token_a, ca_file="ca.pem"),
            RemoteEndpoint("https://runner-b.example:8443", token_b, ca_file="ca.pem"),
        ]
    )
)
```

The server's capability report is the server backend's, with snapshots, pause
and bind mounts marked unsupported. `RemoteBackend` reports the weakest state of each
capability across endpoints, so a required guarantee holds wherever a session lands.
The server's backend keeps its own threat model: the shared-kernel caveats of Podman,
Docker and Kubernetes still apply on the server host.

Live tests run the service over rootless Podman (execution, lease expiry and
reconciliation after the server process is killed) and move a checkpointed workload
between two servers over one rootful engine. That shares one engine, so it is not
cross-host evidence. See the
[remote execution guide](../guides/remote-execution.md) for deployment and the
[remote backend protocol](../architecture/15-remote-backend-protocol.md) for the
semantics.

## Related

- [Remote execution guide](../guides/remote-execution.md)
- [Remote execution compared with Isolattice](../comparisons/remote-execution-vs-isolattice.md)
- [Custom backend guide](../guides/custom-backend.md)
