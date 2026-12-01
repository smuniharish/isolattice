# 15. Remote backend protocol

`isolattice.remote` serves one server-side `Backend` to authenticated clients over
HTTP and a WebSocket. `RemoteServer` owns enforcement, sessions and cleanup;
`RemoteBackend` is an ordinary `Backend`, so the client runtime keeps its policy
validation, bounded streams, timeouts and verified-termination rules. Install the
`remote` extra from a source checkout; see [installation](../getting-started/installation.md).

## Trust model

- The server is trusted. It enforces the policy with its own backend, on its own
  host, and reports the capability evidence of that backend, not of the client.
- Clients authenticate with a bearer token. An `Authenticator` ABC maps the token to
  an owner; `TokenAuthenticator` keeps only SHA-256 digests of tokens with at least
  32 characters and compares them in constant time. Every session belongs to one
  owner; another owner's session is reported as not found. The server refuses an
  owner that is not a 1 to 128 character string, and a raising authenticator fails
  the request without creating a session.
- An optional `RemoteAdmission` ABC rejects policies per owner before any backend
  allocation.
- A server bound beyond loopback refuses to start without an `ssl_context`, and a
  `RemoteEndpoint` beyond loopback requires `https`. Mutual TLS is configured in the
  server's `ssl.SSLContext` and with `client_certificate` on the endpoint.
- Tokens never appear in `repr`, argv, logs or events. Workload stdin is never sent
  in a control request.
- If contact is lost and termination cannot be verified, the outcome remains
  unknown rather than being treated as a successful stop.

![Trusted remote boundary; lost contact is not proof of termination](../assets/diagrams/remote-execution.png)

## Operations

All paths are under `/v1`; requests and responses are JSON bounded to 4 MiB.

| Operation | Path | Semantics |
| --- | --- | --- |
| Health | `GET /v1/health` | Protocol version, accepting flag, session count, capacity and unreconciled count |
| Capabilities | `GET /v1/capabilities` | The server backend's report; snapshots, pause and bind mounts are `UNSUPPORTED` |
| Create session | `POST /v1/sessions` | Requires `Idempotency-Key`; returns the session ID and lease |
| Reconcile admission | `POST /v1/operations/{key}/reconcile` | Owner-scoped reconciliation of the original policy and key; returns verified release |
| Heartbeat | `POST /v1/sessions/{id}/heartbeat` | Extends the lease |
| Close session | `DELETE /v1/sessions/{id}` | Terminates every execution and releases the backend session |
| Create execution | `POST …/executions` | Idempotent on the client-generated execution ID |
| Start | `POST …/executions/{id}/start` | Starts the workload and returns a single-use attach ticket |
| Attach | `GET /v1/attach` | WebSocket carrying stdin, stdout, stderr, exit and failure frames |
| Exit code | `GET …/executions/{id}/exit` | The authoritative exit code |
| Terminate, force | `POST …/executions/{id}/terminate`, `…/force` | Server-side verified termination; returns the report |
| Usage | `GET …/executions/{id}/usage` | The boundary's current `ResourceUsage` |
| Checkpoint | `POST …/executions/{id}/checkpoint` | Body `{"leave_running": bool}`; streams the archive with its SHA-256 digest header |
| Environment | `GET /v1/sessions/{id}/environment`, `POST …/environment/check` | The server's artifact environment; refuses an incompatible recorded one |
| Restore | `POST /v1/sessions/{id}/restores/{execution_id}` | Uploads a digest-checked archive and restores it as a new execution; optional `?keep_connections=true` (the only accepted query); idempotent on the execution ID and mode |

## Idempotency and lost responses

Session creation is journaled in SQLite before the backend allocates anything.
Its operation and session ownership records are committed atomically. The key is
scoped to the owner and bound to a digest of the request:

- A repeated key with the same request replays the stored response, including a
  failure; a different request with the same key is rejected with HTTP 409.
- A request that is still preparing is joined, never run twice.
- An operation interrupted by a server crash is answered with HTTP 503 after the
  restart. It is never rerun, and its possibly allocated resources are reconciled.
- Reconciliation of an unaccepted key records a tombstone before reporting release,
  so a late create cannot allocate after the reconciliation result.

The client retries a create request with the same key within `startup_timeout`.
When acceptance stays unknown, the client raises `TerminationVerificationError`
and does not fail over. It retains the endpoint, policy and owner-scoped key;
an explicit owner cleanup asks the server to close the original session or
confirm its durable closed record. A missing or unreconciled record is not proof
of release, and the client's quota claim remains held until reconciliation.
After the journal lookup, reconciliation waits for an in-flight admission and its
session cleanup under one cleanup deadline; if that deadline expires, the admission
remains owned and the caller can retry with the same key.
When no in-memory session remains, retry confirmation after the server's periodic
reconciliation. Nested cleanup uncertainty takes precedence over a capability
rejection and cannot trigger failover.

## Leases and reconciliation

- The client heartbeats while a session is open. A session without a heartbeat for
  `lease_seconds` (3 to 3600, default 30) begins server-owned cleanup. Expired
  sessions are handled independently; one stalled backend does not prevent another
  session's cleanup from starting.
- Attach tickets are single-use and expire after 60 seconds. A dropped WebSocket
  fails the execution with `SandboxBackendError`, and the server owns boundary
  cleanup rather than reporting a clean exit. Expired unattached tickets and normal
  attach completion also initiate execution cleanup.
- Each session has one cleanup task. A close caller waits at most
  `TerminationPolicy.cleanup_deadline`; a timeout reports
  `TerminationVerificationError` and leaves that task owned and running. Later
  callers join it; once it fails, a later attempt can retry without overlapping it.
  Verified backend closure is not repeated if only journal finalization fails.
- Journal states distinguish `open`, `closing`, `cleanup_pending`, `unreconciled`,
  `released`, and `closed`. `released` means backend cleanup has succeeded; only
  then can the record be finalized as `closed`. If a write fails, in-memory
  ownership and the failure remain available for retry.
- At startup, the server marks unfinished records as unreconciled and attempts
  `Backend.reconcile` for each, except that an already `released` record only needs
  journal finalization. Restart reconciliation is bounded by `max_sessions` active
  tasks; a stalled task stays owned and is not duplicated. Unfinished records count
  against capacity, and failed reconciliation is retried every 30 seconds.
- Failed session cleanup keeps its authenticated owner and session in memory for
  retry. Backend cleanup and journal failures are retained together; a journal
  retry does not repeat an already completed backend close. Successful deletion is
  repeatable while its owner-scoped closed journal record is retained. A bare HTTP
  404 is not a release receipt.
- Preparation failures or cancellation are retained alongside journal-update
  failures; uncertain sessions remain marked for identity-based reconciliation.
- Remote failure logs and unreconciled details report exception types rather than
  arbitrary exception text, which may contain workload or authentication data.
  Remote backend errors use generic messages while retaining their error types.
  Termination reports retain state, counts and the public boundary identity but
  withhold backend-supplied diagnostic notes. Failure reports are omitted when
  no public boundary identity is available. Trusted backends must also avoid
  secrets in capability evidence, names and other metadata they supply.
- Session shutdown waits for accepted checkpoint uploads, exports and their staging
  cleanup before releasing their execution boundaries. Failed staging removals stay
  owned for retry. An export that cannot finish cleanup does not complete the archive
  response.
- Server startup tracks journal and listener ownership before setup. Concurrent
  shutdown waits for startup and prevents it from beginning to serve. Startup
  failure or cancellation retains any cleanup failure; a timed-out or failed
  cleanup remains owned and can be retried with `close()`.
- Server shutdown stops new admissions, joins accepted preparations and sessions up
  to its configured cleanup deadline, and retains unresolved tasks and journal
  ownership for retry. It raises rather than reporting success while cleanup is
  incomplete; callers must retain the server and retry `close()`. Journal operations
  and connection close are serialized until their worker threads settle, even if a
  waiter is cancelled.

## Scheduling and failover

`RemoteBackend` reports the weakest state of each capability across reachable
endpoints, so a required guarantee holds wherever a session lands. Before each
session it probes every endpoint's health and timing, drops unreachable,
non-accepting and full endpoints, and asks an injectable `PlacementStrategy` to
order the rest: least-loaded (default), priority, round-robin or lowest-latency, or
a caller-supplied implementation. A strategy result that is not a permutation of
its candidates is rejected. The backend moves to the next endpoint only when one
definitively rejects the session for capacity or capability. Accepted sessions
never fail over transparently.

## Moving a running workload

A caller moves a running workload explicitly: `checkpoint(key,
leave_running=False)` in a session on one server stops the workload as part of the
dump and publishes the archive to the caller's artifact store, and `restore(key)`
in a session placed on another server uploads it there. The transfer digest is
verified in both directions, and the receiving server checks the recorded
environment before restoring. Transfers are bounded at 16 GiB.

## Limitations

- Snapshots, pause and bind mounts are not carried; run them on the server
  host. A policy that requires them, or has `mounts`, is rejected with
  `SandboxCapabilityError`.
- `Backend.reconcile` is implemented for Podman, Docker and Kubernetes. Sessions on
  other server backends are reported as unreconciled after a crash.
- A persistent adjacent lock file carries a nonblocking OS lock for the journal's
  lifetime. The lock is acquired before recovery and retained until owned work and
  journal closure finish. It is not a distributed lease or fencing token: all
  servers must use the same protected local path and filesystem locking must work.
  Windows directory ACLs are inherited, not validated by the server.
- SQLite operations run in owned, serialized worker tasks. The cleanup deadline does
  not cancel a blocked filesystem or SQLite operation, which can delay subsequent
  journal access even after a cleanup waiter times out.
- Recovery depends on trusted engine or cluster ownership metadata. Kubernetes
  workspace claim UIDs are not persisted across server restarts, while Docker and
  Podman volumes are removed by name after label inspection. A same-labelled
  replacement cannot always be distinguished from the original, and volume
  inspection and removal are not atomic. Do not allow other principals to replace
  or relabel resources in the server's ownership namespace.
- The attach helper is a Python subprocess (`python -m isolattice.remote._attach`).
  On Windows, killing a virtual-environment launcher can leave the helper running
  until the server closes its WebSocket.
- Moves need compatible engines on both servers (see the
  [checkpoint architecture](14-checkpoint-architecture.md)). Established TCP
  connections are closed on crun unless `keep_connections=True` is requested;
  runc refuses checkpoints with established TCP connections. The live test uses
  two servers over one engine, so it is not cross-host evidence.

See the [remote backend page](../backends/remote.md) and the
[remote execution guide](../guides/remote-execution.md).
