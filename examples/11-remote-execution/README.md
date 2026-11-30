---
category: 11
status: runnable
---

# 11 Remote execution

The example starts two `RemoteServer`s that serve rootless Podman sandboxes on
loopback ports, then runs two commands through one `RemoteBackend` whose
`RoundRobinPlacement` puts consecutive sessions on alternate servers. The client runtime
applies the same policy validation, streaming and verified-termination rules as a
local backend; the server enforces the policy with its own backend.

| Script | What it shows | Engine |
| --- | --- | --- |
| [`podman_remote.py`](https://github.com/smuniharish/isolattice/blob/main/examples/11-remote-execution/podman_remote.py) | Token authentication, session journals, round-robin placement, stdin forwarding, remote output, verified termination and lease-owned cleanup | Rootless Podman behind a loopback `RemoteServer` |

## Prerequisites

- Python 3.12+ and `uv sync --extra remote`.
- An explicit rootless Podman connection and a local image containing `/bin/sh`.

## Run

```shell
uv run --extra remote python examples/11-remote-execution/podman_remote.py --connection podman-machine-default --image docker.io/library/alpine:3.22
```

## Expected output

```text
Remote output: remote:hello
Remote exit code: 0
Termination: terminated
Remote output: remote:again
Remote exit code: 0
Termination: terminated
Servers used in turn: [0, 1]
Unreconciled sessions: 0
```

## Acceptance

- The command runs in a Podman container owned by the server, and its stdin and
  output cross the attach WebSocket.
- The termination report comes from the server's verification of the container.
- The first session opens on server 0 and the second on server 1.
- Leaving the server contexts leaves no unreconciled session.
- [`tests/integration/test_podman_backend.py`](https://github.com/smuniharish/isolattice/blob/main/tests/integration/test_podman_backend.py)
  runs the script against a real engine.
  [`tests/integration/test_remote_podman.py`](https://github.com/smuniharish/isolattice/blob/main/tests/integration/test_remote_podman.py)
  also covers lease expiry and reconciliation after a hard-killed server.

## Cleanup

The client `Sandbox` and instance request remote session cleanup when they exit.
The server also starts cleanup when a lease expires and reconciles unfinished
journal records after a restart. Incomplete cleanup raises and remains owned for
retry; it is not proof of release. Only one server may use a journal at a time.

## Security

- The server and client share one process here only to keep the example
  self-contained. A real deployment runs the server on the engine host with a TLS
  `ssl_context`; a server bound beyond loopback refuses to start without one.
- Generate tokens with at least 32 characters and keep them out of source code.
  Each token maps to an owner, and owners never see each other's sessions.
- Clients trust the server to enforce the policy it reports. The server's backend
  shares the host kernel, so kernel and engine exploits remain out of scope.

See [remote execution](../../docs/guides/remote-execution.md)
and the [remote backend protocol](../../docs/architecture/15-remote-backend-protocol.md).
