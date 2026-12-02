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
| `planned_tests` | Tests still to write; not evidence. May be empty when none remain |
| `api`, `architecture`, `examples`, `security` | Canonical documents for the category |

`scripts/validate_repository.py` enforces these rules; see
[examples](examples.md#repository-validator).

## Implemented (partial categories)

| # | Category | Implemented features | Runnable examples |
| --- | --- | --- | --- |
| 1 | Getting started | hello-world, first sandbox, Python script, shell command, multiple commands, async ownership | `podman_hello.py`, `macos_seatbelt.py` |
| 2 | Execution | argv, shell and Python script requests, cwd, explicit environment, allowlisted inheritance (`inherit_environment`), stdin, stdout/stderr streaming, backpressure, capture limits, exit codes, execution events, concurrent execution | `podman_hello.py`, `podman_io.py`, `podman_scripts.py`, `podman_stream_cancel.py`, `podman_event_sink.py` |
| 3 | Security | isolated root, read-only and writable paths, bind mounts, path restrictions, safe cwd, no and enabled network, destination allowlist, inbound/outbound restrictions, egress proxy, environment isolation, secret filtering, process visibility and escape, devices, privileges, combined policies | `podman_hello.py`, `podman_mounts_network.py`, `linux_namespaces.py`, `windows_appcontainer.py`, `kubernetes_network_policy.py`, `podman_audit_log.py` |
| 4 | Resources | CPU, memory, scratch disk bytes and inodes, workspace disk bytes (`workspace_bytes` on Podman), process count, wall time, aggregate (instance) accounting, live usage monitoring (`ExecutionHandle.usage()` on Podman, Linux namespaces, Windows Job Objects, AppContainer and the remote client) | `podman_limits.py`, `podman_instance_budget.py`, `windows_job_limits.py`, `podman_workspace_quota.py` |
| 5 | Lifecycle | run/pause/resume/complete (pause on Linux, Podman and Docker), stop/kill/close, grace/force, children and grandchildren, fork/spawn, detached and daemonized descendants, `multiprocessing` pools and respawning supervisors contained by the boundary (live on Linux, Windows and Podman), `SandboxPool` and `run_supervised` restart supervision, orphan prevention, boundary generation, ownership, stable termination | `podman_pause_resume.py`, `podman_pool_supervisor.py`, `podman_stream_cancel.py`, `windows_job_limits.py` |
| 6 | Async | async-only, concurrent sandboxes, cancellation (cooperative startup, repeated), timeout, race safety (property-tested lifecycle interleavings), bounded cleanup, parent shutdown on signals (`shutdown_on_signals`), failure cleanup, error groups | `podman_stream_cancel.py`, `windows_shutdown_signal.py` |
| 7 | Capabilities | discovery, supported/limited/unsupported, required/preferred/disabled policies with explicit acceptance of unmet preferences, evidence freshness (`max_evidence_age`), preference-scored selection, compatibility explanations, health and capacity (`Sandbox.health()`, `max_instances`), explicit and automatic selection, backend failure | `podman_capabilities.py`, `windows_job_capabilities.py`, `podman_policy_configuration.py` |
| 8 | Native | Linux namespaces/cgroups/Landlock/seccomp, macOS Seatbelt, Windows Job Objects, AppContainer tokens and ACLs, restricted low-integrity token | `windows_job_limits.py`, `windows_job_capabilities.py`, `linux_namespaces.py`, `macos_seatbelt.py`, `windows_appcontainer.py`, `windows_restricted_token.py` |
| 9 | Containers | Docker, Podman, Podman Desktop, rootless, explicit rootful, cgroup v2 budgets, connection provenance, mounts, network and security settings, engine streaming, inspection, verified container cleanup | `podman_hello.py`, `podman_limits.py`, `podman_stream_cancel.py`, `docker_isolated_run.py`, `podman_mounts_network.py` |
| 10 | Kubernetes | local cluster, single-attempt Jobs, namespaces, requests/limits, security contexts, NetworkPolicy with a trusted CNI, ServiceAccount selection with a least-privilege operator RBAC manifest, node selectors on a multi-node cluster, log streaming, orphan recovery (`reconcile`), explicit kubeconfig and context, persistent workspaces on owned PersistentVolumeClaims | `kubernetes_isolated_run.py`, `kubernetes_network_policy.py`, `kubernetes_job.py`, `kubernetes_workspace.py` |
| 11 | Remote execution | endpoint registry, capability negotiation, health and capacity, owner authentication, heartbeat leases, durable idempotency, local journal ownership locking, strict journal schema check, audited offline resolution of unreconciled sessions, orphan cleanup, boundary verification, least-loaded, priority, round-robin, lowest-latency and capability-aware placement, failover on definitive rejection, restart reconciliation with [identity limitations](../architecture/15-remote-backend-protocol.md#limitations), and moving a running workload between servers with a stopping checkpoint | `podman_remote.py` |
| 12 | Snapshots | persistence, export/import, container root snapshots (Podman and Docker Engine), pluggable storage (local and S3), safe extraction, optional signed-manifest authenticity | `podman_workspace_snapshot.py`, `podman_signed_snapshot.py`, `podman_container_snapshot.py`, `docker_snapshots.py` |
| 13 | Checkpoints | process memory/register/thread state, whole process trees with inherited descriptors and tmpfs files via CRIU, stopping checkpoints (`leave_running=False`) for moves, established TCP connections kept across a restore on crun (`keep_connections=True`), same-instance workspace checkpoints, recorded and checked restore environment, checkpoint storage | `podman_checkpoint.py`, `podman_workspace_checkpoint.py` |
| 14 | Customization | custom backend, resource controller (`QuotaResourceController`), event sink and logger, metrics exporter, command runner, snapshot and checkpoint storage, remote authenticator, policy validator, configuration provider, backend resolver and capability reports, versioned contracts, allowlisted plugin loading | `podman_custom_extensions.py`, `podman_remote_authenticator.py`, `podman_policy_configuration.py` |
| 15 | Observability | lifecycle events, structured logs, safe correlation, OpenTelemetry lifecycle event counts, execution-duration and lifetime metrics and sandbox/execution tracing, hash-chained audit log, bounded event retention, output and detail redaction, runtime diagnostics | `podman_event_sink.py`, `podman_otel_metrics.py`, `podman_otel_tracing.py`, `podman_audit_log.py` |
| 16 | Framework integrations | FastAPI lifespan, Starlette, plain asyncio services, Jupyter notebooks, ML training, data processing, LLM-generated code and background workers | `podman_fastapi.py`, `podman_starlette.py`, `podman_asyncio_service.py`, `podman_jupyter.py`, `podman_ml_training.py`, `podman_data_processing.py`, `podman_llm_code.py`, `podman_background_workers.py` |
| 17 | Production workflows | multi-tenant quotas, concurrent service, secure code runner, distributed execution, failover application, complete service, hardened deployment tests (`test_production_hardening.py`) | `podman_multi_tenant.py`, `podman_code_runner_service.py`, `podman_failover.py`, `podman_production_service.py` |
| 18 | Failures | unavailable backend, capability mismatch, survivors of termination, respawned descendants, termination failed, verification unknown, remote disconnect, snapshot and checkpoint corruption, structured exceptions | `podman_failures.py` |
| 19 | Platform qualification | generated version/privilege compatibility matrix, skipped-evidence reporting | `platform_report.py` |

Tests per category are listed in the ledger. The main sources are the unit
contract tests (`test_async_runtime.py`, `test_properties.py`,
`test_termination.py`, `test_runtime_models.py`, `test_runtime_artifacts.py`,
`test_extension_points.py`, `test_s3_store_contract.py` and one contract file per
backend) and the live suites in `tests/integration/`.
See [testing](testing.md).

## Proposed enhancements

No category is still entirely proposed. The following are examples of
enhancements that are not implemented; no delivery date is committed:

- **Restore into an already-running process:** CRIU restore creates a new process
  tree; it cannot merge checkpoint state into an existing process. Support needs
  a different restore mechanism or backend, not a change to the current API
  (category 13).
- **Rootless checkpoints:** The Podman backend currently requires a rootful
  engine for CRIU checkpoint/restore, consistent with the
  [CRIU Podman guide](https://www.criu.org/Podman). Rootless support requires a
  verified privilege and namespace-containment model (category 13).
- **Keep TCP connections on runc:** the tested runc restore path cannot
  re-establish the connections and leaves loopback down. `keep_connections=True`
  therefore remains crun-only; runc support requires compatible runtime support
  or a separately validated restore path (category 13).

Other potential enhancements include remote snapshot transfer, snapshot and
workspace-quota support on additional backends, broader device and mount
controls, general-purpose proxying and automatic secret discovery. See the
[architecture review](architecture-review.md) for current limitations and the
feature ledger for all planned feature entries.

An independent third-party security review remains outstanding (category 19).
It requires an external reviewer; project-maintainer and automated reviews are
not independent.

Hardened deployment tests for the production examples are implemented in
[`tests/integration/test_production_hardening.py`](https://github.com/smuniharish/isolattice/blob/main/tests/integration/test_production_hardening.py).
They inspect real rootless Podman containers, check secret leakage and resource
cleanup, but do not constitute an independent security review or hostile-workload
qualification.

Existing live test evidence is not platform certification or hostile-workload
qualification. See the [tested-platform matrix](../reference/tested-platforms.md)
and [platform limitations](../security/platform-limitations.md).

## Not implemented inside partial categories

- Signer authorization, key custody and rotation remain caller responsibilities
  (category 12); a trusted signature authenticates the manifest, not the workload
  or its authorization.
