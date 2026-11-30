# Remote execution

Isolattice can run workloads on another machine in two ways:

- **Remote engine.** Point `PodmanBackend`, `DockerBackend` or `KubernetesBackend`
  at an engine on another host. The Isolattice runtime stays on your host. See the
  [remote backend page](../backends/remote.md#remote-engines).
- **Remote service.** Run `RemoteServer` next to the engine and connect with
  `RemoteBackend`. The server owns enforcement, leases and cleanup, and reconciles
  its sessions after a crash. This guide covers the service.

Install the extra from a source checkout on both hosts:

```bash
python -m pip install ".[remote]"
```

## Run a server

The server serves exactly one backend. Bind beyond loopback only with TLS; the
constructor refuses otherwise. Keep the journal on durable storage, because a
restarted server reconciles the sessions it lists. Run only one server per journal;
the journal does not fence another server from reconciling its live sessions.

```python
import asyncio
import os
import ssl

from isolattice import PodmanBackend
from isolattice.remote import RemoteServer, TokenAuthenticator


async def serve() -> None:
    context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    context.load_cert_chain("server.pem", "server-key.pem")
    context.load_verify_locations("clients-ca.pem")
    context.verify_mode = ssl.CERT_REQUIRED  # mutual TLS

    server = RemoteServer(
        PodmanBackend(connection="podman-rootless", image="docker.io/library/alpine:3.22"),
        TokenAuthenticator({os.environ["RUNNER_TOKEN_TEAM_A"]: "team-a"}),
        journal="/var/lib/isolattice/remote.sqlite3",
        host="0.0.0.0",
        port=8443,
        ssl_context=context,
        max_sessions=32,
        lease_seconds=30,
    )
    async with server:
        await asyncio.Event().wait()


asyncio.run(serve())
```

| Argument | Default | Meaning |
| --- | --- | --- |
| `journal` | required | SQLite file for idempotent operations and owned sessions |
| `host`, `port` | `127.0.0.1`, `0` | Bind address; `0` picks a free port, see `server.url` |
| `ssl_context` | `None` | Required beyond loopback; require client certificates in it for mTLS |
| `admission` | `None` | A `RemoteAdmission` that rejects policies per owner |
| `max_sessions` | `16` | Capacity includes open, preparing and unreconciled sessions; further creates are rejected with HTTP 503 |
| `lease_seconds` | `30` | 3 to 3600; a session without a heartbeat for this long begins cleanup |
| `termination` | `TerminationPolicy()` | Used for lease expiry, shutdown and reconciliation; `cleanup_deadline` bounds a caller's wait |

To authenticate another way, for example with signed expiring tokens or an
identity provider, subclass `isolattice.remote.Authenticator`, return the owner
(a 1 to 128 character string) or `None` from `authenticate`, and check it with
`isolattice.testing.check_authenticator`. The server refuses any other owner value,
and an authenticator that raises fails the request without creating a session; see
[example 14](https://github.com/smuniharish/isolattice/blob/main/examples/14-customization/podman_remote_authenticator.py).

Leaving the context attempts to terminate and close every session. An incomplete
shutdown raises; retain the server and retry `close()` rather than assuming release.
`server.unreconciled` lists sessions whose resources could not be verified released,
with the reason; the `/v1/health` endpoint reports their count.

## Connect a client

```python
from isolattice import ExecutionRequest, Sandbox, SandboxPolicy
from isolattice.remote import RemoteBackend, RemoteEndpoint

endpoint = RemoteEndpoint(
    "https://runner.example:8443",
    token,
    ca_file="server-ca.pem",
    client_certificate="client.pem",
    client_key="client-key.pem",
)
async with (
    Sandbox(backend=RemoteBackend([endpoint])) as sandbox,
    await sandbox.create(policy=SandboxPolicy()) as instance,
):
    result = await instance.run(ExecutionRequest(argv=("/bin/echo", "hello")))
```

`RemoteBackend` accepts several endpoints. Before each session it probes every
endpoint's health and drops unreachable, non-accepting or full ones. An injectable
`PlacementStrategy` then orders the rest, and the backend tries the next endpoint
only when one definitively rejects the session for capacity or capability.

| Strategy | Order |
| --- | --- |
| `LeastLoadedPlacement()` (default) | Most free capacity first |
| `PriorityPlacement({url: priority})` | Highest priority first, then most free capacity; unlisted URLs have priority 0 |
| `RoundRobinPlacement()` | Rotates the first choice through the configured endpoints, skipping unhealthy ones |
| `LowestLatencyPlacement()` | Fastest measured health probe first |

```python
from isolattice.remote import PriorityPlacement, RemoteBackend

backend = RemoteBackend(
    [primary, standby],
    placement=PriorityPlacement({"https://primary.example:8443": 10}),
)
```

Implement `PlacementStrategy.order` to supply your own. It must return a
permutation of its candidates and must not perform I/O; `RemoteBackend` rejects any
other result with `SandboxBackendError`. `isolattice.testing.check_placement_strategy`
verifies an implementation. Placement never weakens a policy: every endpoint
must still admit and enforce it. `request_timeout` (1 to 600 seconds, default 30)
bounds each control request. `attach_python` selects the interpreter that runs the
attach helper; it must import `isolattice` and `aiohttp`.

The runnable [remote example](https://github.com/smuniharish/isolattice/tree/main/examples/11-remote-execution)
starts a loopback server over rootless Podman and runs a command through it.

## Authentication and admission

Owners partition every session; a token for one owner cannot see, attach to or
terminate another owner's sessions. Implement the `Authenticator` ABC to map tokens
from your own identity system, and `RemoteAdmission` to restrict policies:

```python
from isolattice import NetworkAccess, SandboxCapabilityError, SandboxPolicy
from isolattice.remote import RemoteAdmission


class NoNetwork(RemoteAdmission):
    async def admit(self, owner: str, policy: SandboxPolicy) -> None:
        if policy.network is not NetworkAccess.NONE:
            raise SandboxCapabilityError(f"{owner} may not request network access")
```

## Failure semantics

| Failure | Result |
| --- | --- |
| Lost response to session creation | The client retries with the same idempotency key until `startup_timeout`; the server replays the stored response |
| Acceptance still unknown | `SandboxBackendError`, no failover; an accepted session is released by lease expiry |
| Client host disappears | Heartbeats stop; the server starts session cleanup when the lease expires |
| Attach WebSocket drops | The execution fails with `SandboxBackendError` and the server owns boundary cleanup; it is never reported as a clean exit |
| Cleanup exceeds the deadline | The waiter receives `TerminationVerificationError`; cleanup remains owned and can be joined or retried |
| Server process crashes | The restarted server answers interrupted operations with HTTP 503 and reconciles open sessions by owned labels |
| Termination cannot be verified | `TerminationVerificationError` with the server's report |

## Limitations

- Snapshots, pause and bind mounts are not carried by the protocol. Run them on
  the server host; a policy that requires them, or has any `mounts`, is rejected,
  so a client can never mount the server's host paths.
- Checkpoints are carried, bounded at 16 GiB. To move a running workload, call
  `checkpoint(key, leave_running=False)` in a session on one server and
  `restore(key)` in a session on another; the receiving server refuses an
  incompatible recorded environment. Established TCP connections are closed with
  crun and make the checkpoint fail with runc (see [checkpoints](checkpoints.md)).
- Crash reconciliation needs `Backend.reconcile`, implemented for Podman, Docker and
  Kubernetes. Other server backends report such sessions as unreconciled.
- The journal requires exclusive server ownership. Recovery also depends on trusted
  engine or cluster ownership metadata, including the identity limitations in the
  [protocol](../architecture/15-remote-backend-protocol.md#limitations).
- Running workloads never move implicitly: failover applies only to new sessions.
- The server is trusted to enforce what it reports. Its backend's threat model still
  applies: container, Pod and namespace backends share the server's kernel.

See the [remote backend protocol](../architecture/15-remote-backend-protocol.md) and
the [comparison with remote execution services](../comparisons/remote-execution-vs-isolattice.md).
