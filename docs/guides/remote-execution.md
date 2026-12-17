# Remote execution

Isolattice can run workloads on another machine in two ways:

- **Remote engine.** Point `PodmanBackend`, `DockerBackend` or `KubernetesBackend`
  at an engine on another host. The Isolattice runtime stays on your host. See the
  [remote backend page](../backends/remote.md#remote-engines).
- **Remote service.** Run `RemoteServer` next to the engine and connect with
  `RemoteBackend`. The server owns enforcement, leases and cleanup, and reconciles
  its sessions after a crash. This guide covers the service.

Install the extra on both hosts:

```bash
python -m pip install "isolattice[remote]"
```

## Run a server

The server serves exactly one backend. Bind beyond loopback only with TLS; the
constructor refuses otherwise. Keep the journal on durable storage, because a
restarted server reconciles the sessions it lists. Provision a private directory
for it before starting the service; the storage and ownership requirements are in
[journal operations](#journal-operations).

```python
import asyncio
import os
import ssl

from isolattice import PodmanBackend, PodmanBackendConfiguration
from isolattice.remote import (
    RemoteServer,
    RemoteServerConfiguration,
    TokenAuthenticator,
    TokenAuthenticatorConfiguration,
)


async def serve() -> None:
    context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    context.load_cert_chain("server.pem", "server-key.pem")
    context.load_verify_locations("clients-ca.pem")
    context.verify_mode = ssl.CERT_REQUIRED  # mutual TLS

    server = RemoteServer(
        RemoteServerConfiguration(
            PodmanBackend(
                PodmanBackendConfiguration(
                    connection="podman-rootless", image="docker.io/library/alpine:3.22"
                )
            ),
            TokenAuthenticator(
                TokenAuthenticatorConfiguration({os.environ["RUNNER_TOKEN_TEAM_A"]: "team-a"})
            ),
            journal="/var/lib/isolattice/remote.sqlite3",
            host="0.0.0.0",
            port=8443,
            ssl_context=context,
            max_sessions=32,
            lease_seconds=30,
        )
    )
    async with server:
        await asyncio.Event().wait()


asyncio.run(serve())
```

`RemoteServerConfiguration` validates every field when it is built:

| Field | Default | Meaning |
| --- | --- | --- |
| `backend` | required | The server-side `Backend` every session runs on |
| `authenticator` | required | An `Authenticator` mapping bearer tokens to owners |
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

## Journal operations

**Implemented, with platform limitations.** One server owns each journal. A
nonblocking OS lock on the persistent `<journal>.lock` file is acquired before
SQLite is opened or reconciliation begins. Another server opening that same path
fails with `SandboxBackendError`; the file's presence alone does not mean it is
locked. Do not remove, replace or rename the lock file or journal while a server
can access them. A successful shutdown closes the database before releasing the
lock. An incomplete shutdown keeps ownership until cleanup is retried successfully.
Process termination releases the lock once all processes holding its descriptor
have exited; lock descriptors are not inherited across `exec`. Windows may release
a terminated process's lock shortly after the process exits, so a replacement
server that starts immediately can fail and should be retried rather than forced.

Use persistent local storage that provides reliable SQLite WAL, file locking,
atomic writes and durability. NFS, network filesystems, object storage and shared
folders with unreliable locking are not supported; the server does not reliably
detect them. On POSIX, the existing journal directory must belong to the service
user and have no group or other permissions, and existing journal and sidecar files
must be private and owned by that user. New database and lock files are created
with mode `0600`. On Windows, files inherit the directory ACL: **the server does
not validate or restrict that ACL**. An administrator must create a private
directory, restrict its inherited ACL to the service identity and trusted
administrators, and protect existing database, sidecar and lock files. Do not let
other principals replace these files or their directory.

SQLite uses WAL and `synchronous=FULL`. Its worker operations remain owned and
serialized after caller cancellation. `cleanup_deadline` bounds a wait; it cannot
stop a blocked SQLite or filesystem call. A blocked worker or incomplete cleanup
can therefore retain journal ownership beyond the deadline.

### Backup and restore

Use SQLite's [online backup API](https://www.sqlite.org/backup.html), not a copy of
the main database while WAL is active. The following creates a new backup in an
already private directory; on Windows, provision the destination ACL first.
The source can remain open, but the backup is a point-in-time snapshot.

```python
import contextlib
import os
import sqlite3
import sys
from pathlib import Path

source = Path(sys.argv[1]).resolve()
backup = Path(sys.argv[2])
descriptor = os.open(backup, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
os.close(descriptor)
with (
    contextlib.closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as src,
    contextlib.closing(sqlite3.connect(backup)) as dst,
):
    src.backup(dst)
    if dst.execute("PRAGMA integrity_check").fetchone() != ("ok",):
        raise RuntimeError("journal backup failed integrity_check")
```

Save and run this with the source and new backup paths as its arguments. Treat a
failed or interrupted backup as invalid, protect backups like the journal, and
verify that the backup connection has closed before copying the backup.

To restore, stop the old server and verify shutdown and ownership release. Check
the backup with `PRAGMA integrity_check`, then copy it into a **new private
directory** under the configured journal name; do not combine it with old WAL,
shared-memory or lock files. Ensure no other server can use the original journal.
Before starting recovery, inventory the backend resources and changes since the
snapshot: a backup can omit later allocations, and the current backend recovery
model cannot distinguish all same-labelled replacements. Resolve ambiguous
resources with the operator; never assume that an absent backup record proves
release. Restart against the same trusted backend and inspect
`server.unreconciled`, health and logs for unfinished sessions.

Monitor ownership-conflict startup errors, `unreconciled` counts, repeated
reconciliation warnings, cleanup still running and incomplete shutdown. Logs
include exception types rather than arbitrary workload or authentication data.

### Recover unreconciled sessions

A session stays unreconciled when the server cannot prove its resources were
released: an allocation whose outcome is unknown, a resource whose identity no
longer matches the journal, a Docker or Podman workspace volume still present after
a restart, or an unavailable engine or cluster. The server keeps retrying, keeps
the session's capacity and never
deletes anything it cannot attribute. See
[preparation recovery](../architecture/15-remote-backend-protocol.md#preparation-recovery).

```mermaid
flowchart TD
    A[Session unreconciled] --> B{Transient engine or cluster failure?}
    B -- yes --> C[Fix it; the server retries automatically]
    B -- no --> D[Stop the server]
    D --> E[List sessions with unreconciled_sessions]
    E --> F[Inventory resources labelled with the sandbox ID]
    F --> G{Resource proven to be the session's own?}
    G -- yes --> H[Delete it with the engine or cluster tools]
    G -- no --> I[Leave it; investigate ownership]
    H --> J[Verify that nothing labelled with the sandbox ID remains]
    J --> K[resolve_unreconciled_session with the evidence]
    K --> L[Restart the server]
```

1. Stop the server; the operator functions take the journal's exclusive lock and
   fail while it is running.
2. List the sessions:

    ```python
    import asyncio
    from isolattice.remote import UnreconciledSessionsRequest, unreconciled_sessions

    request = UnreconciledSessionsRequest("/srv/isolattice/journal.sqlite3")
    for session in asyncio.run(unreconciled_sessions(request)):
        print(session.sandbox_id, session.owner, session.detail)
    ```

3. Inventory the backend by the sandbox label, for example
   `docker ps -a --filter label=io.isolattice.sandbox=<id>` and the matching
   `volume ls` and `image ls`, `podman ps -a`, `podman pod ls` and `podman volume ls`
   with the same filter, or `kubectl get pods,jobs,networkpolicies,pvc -n <namespace>
   -l io.isolattice.sandbox=<id>`. Delete only resources you have confirmed belong to
   that session, then repeat the inventory until it is empty.
4. Record how you verified the release:

    ```python
    from isolattice.remote import UnreconciledSessionResolution, resolve_unreconciled_session

    asyncio.run(
        resolve_unreconciled_session(
            UnreconciledSessionResolution(
                "/srv/isolattice/journal.sqlite3",
                "<sandbox id>",
                evidence="2025-01-01 ops: docker ps/volume ls/image ls by sandbox label empty",
            )
        )
    )
    ```

Resolution only closes the journal record; it never touches backend resources,
and only an `unreconciled` session can be resolved. The previous state, detail
and evidence remain in the journal's `resolutions` audit table. Do not
put secrets in the evidence.

## Connect a client

```python
from isolattice import (
    ExecutionRequest,
    Sandbox,
    SandboxConfiguration,
    SandboxCreateRequest,
    SandboxPolicy,
)
from isolattice.remote import RemoteBackend, RemoteBackendConfiguration, RemoteEndpoint

endpoint = RemoteEndpoint(
    "https://runner.example:8443",
    token,
    ca_file="server-ca.pem",
    client_certificate="client.pem",
    client_key="client-key.pem",
)
async with (
    Sandbox(
        SandboxConfiguration(backend=RemoteBackend(RemoteBackendConfiguration([endpoint])))
    ) as sandbox,
    await sandbox.create(SandboxCreateRequest(policy=SandboxPolicy())) as instance,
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
| `PriorityPlacement(PriorityPlacementConfiguration({url: priority}))` | Highest priority first, then most free capacity; unlisted URLs have priority 0 |
| `RoundRobinPlacement()` | Rotates the first choice through the configured endpoints, skipping unhealthy ones |
| `LowestLatencyPlacement()` | Fastest measured health probe first |

```python
from isolattice.remote import (
    PriorityPlacement,
    PriorityPlacementConfiguration,
    RemoteBackend,
    RemoteBackendConfiguration,
)

backend = RemoteBackend(
    RemoteBackendConfiguration(
        [primary, standby],
        placement=PriorityPlacement(
            PriorityPlacementConfiguration({"https://primary.example:8443": 10})
        ),
    )
)
```

Implement `PlacementStrategy.order(request: PlacementRequest, /)` (contract
version 3) to supply your own. It must return a permutation of
`request.candidates` and must not perform I/O; `RemoteBackend` rejects any
other result with `SandboxBackendError`. `isolattice.testing.check_placement_strategy`
verifies an implementation. Placement never weakens a policy: every endpoint
must still admit and enforce it. `request_timeout` (1 to 600 seconds, default 30)
bounds each control request. These are `RemoteBackendConfiguration` fields, and
`attach_python` selects the interpreter that runs the
attach helper; it must import `isolattice` and `aiohttp`.

The runnable [remote example](https://github.com/smuniharish/isolattice/tree/main/examples/11-remote-execution)
starts a loopback server over rootless Podman and runs a command through it.

## Authentication and admission

Owners partition every session; a token for one owner cannot see, attach to or
terminate another owner's sessions. Implement the `Authenticator` ABC (contract
version 3, `authenticate(request: AuthenticationRequest, /)`) to map
`request.token` from your own identity system, and `RemoteAdmission` to restrict policies:

```python
from isolattice import NetworkAccess, SandboxCapabilityError
from isolattice.remote import RemoteAdmission, RemoteAdmissionRequest


class NoNetwork(RemoteAdmission):
    contract_version = 3

    async def admit(self, request: RemoteAdmissionRequest, /) -> None:
        if request.policy.network is not NetworkAccess.NONE:
            raise SandboxCapabilityError(f"{request.owner} may not request network access")
```

## Failure semantics

| Failure | Result |
| --- | --- |
| Lost response to session creation | The client retries with the same idempotency key until `startup_timeout`; the server replays the stored response |
| Acceptance still unknown | `SandboxBackendError`, no failover; an accepted session is released by lease expiry |
| Client host disappears | Heartbeats stop; the server starts session cleanup when the lease expires |
| Attach WebSocket drops | The execution fails with `SandboxBackendError` and the server owns boundary cleanup; it is never reported as a clean exit |
| Cleanup exceeds the deadline | The waiter receives `TerminationVerificationError`; cleanup remains owned and can be joined or retried |
| Server process crashes | The restarted server answers interrupted operations with HTTP 503 and reconciles unfinished sessions from journaled identities; sessions it cannot prove released stay unreconciled |
| Termination cannot be verified | `TerminationVerificationError` with the server's report |

## Limitations

- Snapshots, pause and bind mounts are not carried by the protocol. Run them on
  the server host; a policy that requires them, or has any `mounts`, is rejected,
  so a client can never mount the server's host paths.
- Checkpoints are carried, bounded at 16 GiB. To move a running workload, call
  `checkpoint(CheckpointRequest(key, leave_running=False))` in a session on one
  server and `restore(CheckpointRestoreRequest(key))` on another; the receiving server refuses an
  incompatible recorded environment. Established TCP connections are closed with
  crun and make the checkpoint fail with runc (see [checkpoints](checkpoints.md)).
- Crash reconciliation needs `Backend.reconcile_recoverable`, implemented for
  Podman, Docker and Kubernetes. Other server backends report such sessions as
  unreconciled.
- The journal requires exclusive server ownership. Recovery also depends on trusted
  engine or cluster ownership metadata, including the identity limitations in the
  [protocol](../architecture/15-remote-backend-protocol.md#limitations).
- Running workloads never move implicitly: failover applies only to new sessions.
- The server is trusted to enforce what it reports. Its backend's threat model still
  applies: container, Pod and namespace backends share the server's kernel.

See the [remote backend protocol](../architecture/15-remote-backend-protocol.md) and
the [comparison with remote execution services](../comparisons/remote-execution-vs-isolattice.md).
