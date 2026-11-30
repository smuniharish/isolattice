---
category: 17
status: runnable
---

# 17 Production workflows

These examples combine the framework's building blocks the way a deployed service
would. They show the mechanisms; they are not a qualification. The built-in
backends share the host (or node) kernel, so kernel, engine, runtime or cluster
exploits are outside their threat model, and none is certified for hostile
multi-tenant use.

| Script | What it shows | Engine |
| --- | --- | --- |
| [`podman_multi_tenant.py`](https://github.com/smuniharish/isolattice/blob/main/examples/17-production-workflows/podman_multi_tenant.py) | Per-tenant instance and memory quotas with `QuotaResourceController`, concurrent tenants, refusal of unbounded claims and release after verified cleanup | Rootless Podman |
| [`podman_code_runner_service.py`](https://github.com/smuniharish/isolattice/blob/main/examples/17-production-workflows/podman_code_runner_service.py) | A code-execution service: `RemoteServer` with bearer-token authentication and a server-side `RemoteAdmission` that refuses weak policies and unknown owners | Rootless Podman |
| [`podman_failover.py`](https://github.com/smuniharish/isolattice/blob/main/examples/17-production-workflows/podman_failover.py) | `PriorityPlacement` across a primary and a standby server; new sessions move to the standby when the primary shuts down | Rootless Podman |
| [`podman_production_service.py`](https://github.com/smuniharish/isolattice/blob/main/examples/17-production-workflows/podman_production_service.py) | A complete service: TOML policies, a baseline validator, tenant quotas, a worker pool, output redaction, an HMAC audit log and signal-driven shutdown | Rootless Podman |

## Prerequisites

- Python 3.12+ and `uv sync --extra remote` (the remote examples use `aiohttp`).
- An explicit rootless Podman connection and a local image containing `/bin/sh`
  and `/bin/echo`, for example `docker.io/library/alpine:3.22`.
- The memory quotas need an engine that enforces memory limits (cgroup v2).

## Run

```shell
uv run --extra remote python examples/17-production-workflows/podman_multi_tenant.py --connection podman-machine-default --image docker.io/library/alpine:3.22
uv run --extra remote python examples/17-production-workflows/podman_code_runner_service.py --connection podman-machine-default --image docker.io/library/alpine:3.22
uv run --extra remote python examples/17-production-workflows/podman_failover.py --connection podman-machine-default --image docker.io/library/alpine:3.22
uv run --extra remote python examples/17-production-workflows/podman_production_service.py --connection podman-machine-default --image docker.io/library/alpine:3.22
```

## Expected output

`podman_multi_tenant.py`:

```text
acme usage: (2, 268435456)
acme third instance: refused
globex unaffected: True
Outputs: acme-1, acme-2, globex-1
acme usage after release: (0, 0)
Unbounded memory claim: refused
acme admitted again: acme-again
```

`podman_code_runner_service.py`:

```text
alice: 42
alice with network: refused (SandboxCapabilityError)
alice without memory limit: refused (SandboxCapabilityError)
mallory: refused (SandboxCapabilityError)
unknown token: refused (SandboxBackendError)
Open sessions after requests: 0
Unreconciled sessions: 0
```

The server also logs three redacted capability refusals on stderr. The unknown
token is rejected before admission.

`podman_failover.py`:

```text
Before outage: job-1 on primary
Primary closed with sessions open: 0
After outage: job-2 on standby
Unreconciled sessions: 0
```

`podman_production_service.py`:

```text
Debug policy refused by baseline: True
Tenant instances in use: 2
Shutdown signal: SIGINT
Tenant instances after shutdown: 0
Job outputs: ['10', 'bye', 'hello', 'token=[REDACTED]']
Audit log verified: True
Token in audit log: False
```

## Acceptance

- A quota refusal happens before any container is created, never affects another
  tenant, and a claim is returned only after verified cleanup. A claim is the
  worst case the policy permits: memory and processes per execution times
  `max_concurrent_executions`.
- The code runner admits only owners and policies its `RemoteAdmission` accepts;
  an unknown token is refused by authentication before admission runs.
- Failover moves only new sessions. A primary that shuts down first terminates and
  verifies its own sessions; work lost with a server is reported, never re-run.
- The production service refuses a weak configured policy, shuts down on a signal,
  releases every quota claim and produces a verifiable audit log without the secret.
- [`tests/integration/test_podman_backend.py`](https://github.com/smuniharish/isolattice/blob/main/tests/integration/test_podman_backend.py)
  runs every script against a real engine; CI runs them over a local socket and SSH.
- [`tests/integration/test_production_hardening.py`](https://github.com/smuniharish/isolattice/blob/main/tests/integration/test_production_hardening.py)
  runs each script as a deployment would: with `-X dev -W error`, in a scrubbed
  environment holding a host-only canary secret. It inspects every workload
  container as soon as Podman creates it, independently of the backend. The test
  requires a read-only root, no capabilities, `no-new-privileges`, user 65534,
  disabled networking, private namespaces and no restart policy. It also requires
  that the canary never reaches a container or the output, that no owned container,
  pod or volume is left behind, and that stderr carries only sub-second asyncio
  slow-callback notices and the code runner's three redacted refusal warnings.

## Cleanup

Each script owns its servers, sandboxes, pools and audit log with context managers
or `try`/`finally`; temporary journals, configuration and audit files are deleted.

## Security

- Servers and clients share one process and bind to loopback only to keep the
  examples self-contained. In production each `RemoteServer` runs on its engine
  host behind TLS (mTLS recommended), with journals on durable storage.
- Tokens are generated per run; real deployments keep them in a secret store and
  rotate them. Never pass host credentials to workloads.
- Quotas count what policies permit, not measured use; they are admission control,
  not a substitute for engine limits.
- Hostile tenants may need VM or microVM boundaries; shared-kernel backends give no
  protection against kernel compromise.

See [deployment](../../docs/operations/deployment.md),
[remote execution](../../docs/backends/remote.md) and
[security best practices](../../docs/security/best-practices.md).
