# Feature coverage

[docs/development/features.yml](https://github.com/smuniharish/isolattice/blob/main/docs/development/features.yml)
is the feature ledger. It maps each of the 19 example categories to the features
it plans, the subset that is implemented, the tests and runnable examples that
exercise them, and the tests still planned. This page summarizes it and compares
it with the code.

Implemented means implemented within each backend's threat model: shared-kernel
backends do not defend against kernel exploits, and no backend is certified for
hostile multi-tenant code.

## Ledger format

| Field | Meaning |
| --- | --- |
| `id`, `category` | Unique identifier and category number 1–19 (matches `examples/NN-*`) |
| `status` | `partial` (some features implemented) or `proposed` (none) |
| `features` | Everything the category plans |
| `implemented` | Subset of `features` that exists in code (`partial` only) |
| `tests` | Test sources that import `isolattice` and exercise the implementation; empty for `proposed` |
| `runnable_examples` | Scripts under `examples/`, each named in one of the `tests` |
| `planned_tests` | Tests still to write; not evidence |
| `api`, `architecture`, `examples`, `security` | Canonical documents for the category |

`scripts/validate_repository.py` enforces these rules; see
[examples](examples.md#repository-validator).

## Implemented (partial categories)

| # | Category | Implemented features | Runnable examples |
| --- | --- | --- | --- |
| 1 | Getting started | hello-world, first sandbox, Python script, shell command, multiple commands, async ownership | `podman_hello.py`, `macos_seatbelt.py` |
| 2 | Execution | argv, shell and Python script requests, cwd, explicit environment, allowlisted inheritance (`inherit_environment`), stdin, stdout/stderr streaming, backpressure, capture limits, exit codes, execution events, concurrent execution | `podman_hello.py`, `podman_io.py`, `podman_scripts.py`, `podman_stream_cancel.py`, `podman_event_sink.py` |
| 3 | Security | isolated root, read-only and writable paths, bind mounts, path restrictions, safe cwd, no and enabled network, destination allowlist, inbound/outbound restrictions, egress proxy, environment isolation, secret filtering, process visibility and escape, devices, privileges, combined policies | `podman_hello.py`, `podman_mounts_network.py`, `linux_namespaces.py`, `windows_appcontainer.py`, `kubernetes_network_policy.py`, `podman_audit_log.py` |
| 4 | Resources | CPU, memory, scratch disk bytes and inodes, process count, wall time, aggregate (instance) accounting | `podman_limits.py`, `podman_instance_budget.py`, `windows_job_limits.py` |
| 5 | Lifecycle | run/pause/resume/complete (pause on Linux, Podman and Docker), stop/kill/close, grace/force, children and grandchildren, fork/spawn, detached and daemonized descendants, `multiprocessing` pools and respawning supervisors contained by the boundary (live on Linux, Windows and Podman), `SandboxPool` and `run_supervised` restart supervision, orphan prevention, boundary generation, ownership, stable termination | `podman_pause_resume.py`, `podman_pool_supervisor.py`, `podman_stream_cancel.py`, `windows_job_limits.py` |
| 6 | Async | async-only, concurrent sandboxes, cancellation (cooperative startup, repeated), timeout, bounded cleanup, failure cleanup, error groups | `podman_stream_cancel.py` |
| 7 | Capabilities | discovery, supported/limited/unsupported, explicit selection, automatic selection, backend failure | `podman_capabilities.py`, `windows_job_capabilities.py`, `podman_policy_configuration.py` |
| 8 | Native | Linux namespaces/cgroups/Landlock/seccomp, macOS Seatbelt, Windows Job Objects, AppContainer tokens and ACLs, restricted low-integrity token | `windows_job_limits.py`, `windows_job_capabilities.py`, `linux_namespaces.py`, `macos_seatbelt.py`, `windows_appcontainer.py`, `windows_restricted_token.py` |
| 9 | Containers | Docker, Podman, Podman Desktop, rootless, explicit rootful, cgroup v2 budgets, connection provenance, mounts, network and security settings, engine streaming, inspection, verified container cleanup | `podman_hello.py`, `podman_limits.py`, `podman_stream_cancel.py`, `docker_isolated_run.py`, `podman_mounts_network.py` |
| 10 | Kubernetes | local cluster, single-attempt Jobs, namespaces, requests/limits, security contexts, NetworkPolicy with a trusted CNI, ServiceAccount selection with a least-privilege operator RBAC manifest, node selectors on a multi-node cluster, log streaming, orphan recovery (`reconcile`), explicit kubeconfig and context | `kubernetes_isolated_run.py`, `kubernetes_network_policy.py`, `kubernetes_job.py` |
| 11 | Remote execution | endpoint registry, capability negotiation, health and capacity, owner authentication, heartbeat leases, durable idempotency, orphan cleanup, boundary verification, least-loaded, priority, round-robin, lowest-latency and capability-aware placement, failover on definitive rejection | `podman_remote.py` |
| 12 | Snapshots | persistence, export/import, container root snapshots (Podman and Docker Engine), pluggable storage (local and S3), safe extraction, optional signed-manifest authenticity | `podman_workspace_snapshot.py`, `podman_signed_snapshot.py`, `podman_container_snapshot.py`, `docker_snapshots.py` |
| 13 | Checkpoints | process memory/register/thread state via CRIU, checkpoint storage | `podman_checkpoint.py` |
| 14 | Customization | custom backend, event sink and logger, metrics exporter, command runner, snapshot and checkpoint storage, remote authenticator, policy validator, configuration provider, backend resolver and capability reports, versioned contracts, allowlisted plugin loading | `podman_custom_extensions.py`, `podman_remote_authenticator.py`, `podman_policy_configuration.py` |
| 15 | Observability | lifecycle events, structured logs, safe correlation, OpenTelemetry lifecycle event counts, execution-duration and lifetime metrics and sandbox/execution tracing, hash-chained audit log, bounded event retention, output and detail redaction, runtime diagnostics | `podman_event_sink.py`, `podman_otel_metrics.py`, `podman_otel_tracing.py`, `podman_audit_log.py` |
| 16 | Framework integrations | FastAPI lifespan owns a sandbox and runs a fixed command through an injected backend | `podman_fastapi.py` |
| 18 | Failures | unavailable backend, capability mismatch, termination failed, verification unknown, respawned descendants, snapshot corruption, structured exceptions | `podman_failures.py` |

Tests per category are listed in the ledger. The main sources are the unit
contract tests (`test_async_runtime.py`, `test_properties.py`,
`test_termination.py`, `test_runtime_models.py`, `test_runtime_artifacts.py`,
`test_extension_points.py`, `test_s3_store_contract.py` and one contract file per
backend) and the live suites in `tests/integration/`.
See [testing](testing.md).

## Proposed

These have no implementation. The ledger lists `tests: []` for them.

| # | Category | What is proposed |
| --- | --- | --- |
| 17 | Production workflows | Multi-tenant services, secure code runners, distributed and failover applications |
| 19 | Platform qualification | A broader version/privilege compatibility matrix, skipped-evidence reporting and independent security review |

Also proposed, inside otherwise partial or ledger-proposed categories:

- Starlette-specific, Jupyter, ML, data-processing, LLM and background-worker
  integrations beyond the FastAPI lifespan example (category 16).
- Kubernetes persistent volumes (category 10).
- Proxies, devices, arbitrary mounts, secret filtering and process-escape
  controls beyond the guarantees explicitly provided by each backend
  (category 3).

Existing live test evidence is not platform certification or hostile-workload
qualification. See the [tested-platform matrix](../reference/tested-platforms.md)
and [platform limitations](../security/platform-limitations.md).

## Not implemented inside partial categories

- Signer authorization, key custody and rotation remain caller responsibilities
  (category 12); a trusted signature authenticates the manifest, not the workload
  or its authorization.
