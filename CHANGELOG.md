# Changelog

## 0.4.0

Released on PyPI on 2026-12-17.

Breaking: every exported operation now takes at most one validated request or
configuration model. The *Migrating to 0.4* guide (`docs/guides/migrating-to-0.4.md`) gives
the complete old-to-new mapping; no compatibility wrappers remain.

- `SandboxInstance.snapshot()` takes a `SnapshotRequest`,
  `ExecutionHandle.snapshot_container()` a `ContainerSnapshotRequest` and
  `ExecutionHandle.cancel()` a `CancellationRequest`. `Sandbox.list_artifacts()`
  takes an `ArtifactListRequest` and `Sandbox.delete_artifact()` an
  `ArtifactDeletionRequest`. `SandboxPool.map()` takes an `ExecutionBatchRequest`.
- Advance `ConfigurationProvider` to contract version 3: `policy()` takes a
  `PolicyLookupRequest`. `MappingConfigurationProvider` takes a
  `MappingConfigurationProviderConfiguration`, and
  `check_configuration_provider()` a `ConfigurationProviderCheck`.
- Advance `ArtifactStore` to contract version 4 (`exists(ArtifactExistenceRequest)`,
  `delete(ArtifactDeletionRequest)` and `list(ArtifactListRequest)`) and
  `ArtifactSigner` to version 3 (`sign(ArtifactSigningRequest)`).
- Advance `BackendSession` to contract version 5: `export_workspace()`,
  `import_workspace()`, `import_root()` and `check_restore_environment()` take
  `WorkspaceExportRequest`, `WorkspaceImportRequest`, `RootImportRequest` and
  `RestoreEnvironmentRequest`. Advance `TerminationDriver` to version 3:
  `signal()` takes a `TerminationSignalRequest`.
- Advance `Redactor` to contract version 4: the constructor takes an optional
  `RedactorConfiguration` and `redact_output()` an `OutputRedactionRequest`.
- `LoggingEventSink`, `FanOutEventSink` and `RecordingEventSink` take
  `LoggingEventSinkConfiguration`, `FanOutEventSinkConfiguration` and
  `RecordingEventSinkConfiguration`; `ShutdownSignals` and `shutdown_on_signals()`
  take a `ShutdownSignalsConfiguration`; `QuotaResourceController.usage()` takes
  a `QuotaUsageRequest`.
- Remote: advance `Authenticator` to contract version 3
  (`authenticate(AuthenticationRequest)`) and `PlacementStrategy` to version 3
  (`order(PlacementRequest)`). `TokenAuthenticator` takes a
  `TokenAuthenticatorConfiguration`, which excludes tokens from `repr()`;
  `PriorityPlacement` takes a `PriorityPlacementConfiguration`, and
  `unreconciled_sessions()` an `UnreconciledSessionsRequest`.
- Every migrated operation and built-in driver raises `TypeError` for an
  argument of the wrong type, and the `isolattice.testing` conformance checks
  require custom stores and configuration providers to do the same.
- `tests/unit/test_public_api_contract.py` now checks parameter types as well as
  counts: an operational input must be a documented frozen request or
  configuration model or an allowlisted runtime handle. Negative tests prove
  that scalar, mapping and collection inputs fail the check.
- Record the repository dead-code audit in `docs/development/dead-code-audit.md`.

The single-object migrations below were developed for 0.4.0 after the 0.3.1
release.

- `Sandbox.create()` now requires a `SandboxCreateRequest`, including when using
  the default policy and no snapshots.
- `ExecutionRequest.shell()` and `ExecutionRequest.python()` now require a
  `ShellExecutionRequest` or `PythonExecutionRequest` respectively. Pass script
  arguments via the model's `args` tuple, rather than as variadic factory inputs.
- Checkpoint creation and restore now require `CheckpointRequest` and
  `CheckpointRestoreRequest`, respectively.
- `run_supervised()` now takes a `SupervisedExecutionRequest` containing the
  instance or pool, execution, and optional restart policy.
- `inherit_environment()` now takes an `EnvironmentInheritanceRequest` and
  snapshots only allowlisted variables.
- Advance `Backend` and `BackendSession` contracts to version 4: every backend
  operation takes one validated, immutable request object as its only
  positional argument (`PreparationRequest`, `RecoverablePreparationRequest`,
  `ReconciliationRequest`, `RecoverableReconciliationRequest`,
  `BoundaryCreationRequest`, `BoundaryRestoreRequest`, `BoundaryStartRequest`,
  `ExitCodeRequest`, `BoundaryTerminationRequest`, `BoundaryCheckpointRequest`
  and `BoundarySnapshotRequest`). Implementations pinned to version 3 are
  rejected when the class is defined.
- `terminate_boundary()` now takes a `DriverTerminationRequest`, and
  `RecoveryContext.resource_token()` takes a single `RecoveryResource`.
- Advance `ArtifactStore` and `ArtifactVerifier` contracts to version 3:
  `publish()` takes an `ArtifactPublication`, `fetch()` an `ArtifactFetch` and
  `verify()` a `SignatureVerification`. `LocalArtifactStore` and
  `S3ArtifactStore` take `LocalArtifactStoreConfiguration` and
  `S3ArtifactStoreConfiguration`; the S3 configuration freezes `client_options`.
- `Ed25519ArtifactSigner` and `Ed25519ArtifactVerifier` take
  `Ed25519SignerConfiguration` and `Ed25519VerifierConfiguration`. The verifier
  configuration accepts raw public-key bytes, replacing `from_public_bytes()`.
- `Sandbox` takes one `SandboxConfiguration` and `SandboxPool` one
  `SandboxPoolConfiguration`. Both validate and freeze their fields when built;
  `trusted_artifact_verifiers` defaults to an empty read-only mapping instead of
  `None`, and `artifact_secrets` is excluded from `repr()`.
- Advance the `Redactor` contract to version 3: `spans()` and `redact()` take a
  `RedactionRequest`. `SecretRedactor`, `RegexRedactor`, `RedactingEventSink`
  and `AuditLogEventSink` take `SecretRedactorConfiguration`,
  `RegexRedactorConfiguration`, `RedactingEventSinkConfiguration` and
  `AuditLogConfiguration`; `verify_audit_log()` takes an `AuditLogVerification`;
  `FanOutEventSink` takes one sequence of sinks. Secrets and HMAC keys are
  excluded from `repr()`.
- Advance `BackendResolver` and `CommandRunner` contracts to version 3:
  `resolve()` takes a `ResolutionRequest` and `spawn()` a `CommandRequest`,
  which rejects a string, empty or NUL-containing argv. `select_backend()` takes a
  `BackendSelectionRequest`, `policy_compatibility()` a `CompatibilityRequest`,
  `Candidate.unsatisfied()` a `PolicyRequirement` and `BackendReport.is_fresh()`
  an `EvidenceFreshness`. `CapabilityResolver`, `BaselinePolicyValidator`,
  `TomlConfigurationProvider` and `QuotaResourceController` take
  `CapabilityResolverConfiguration`, `BaselinePolicyConfiguration`,
  `TomlConfigurationProviderConfiguration` and `QuotaConfiguration`;
  `ResourceClaim.from_policy()` takes a `ResourceClaimRequest` and
  `load_trusted_plugin()` a `PluginLoadRequest`.
- Every built-in backend takes one validated, immutable configuration model:
  `PodmanBackendConfiguration`, `DockerBackendConfiguration`,
  `KubernetesBackendConfiguration`, `LinuxNamespaceBackendConfiguration`,
  `MacOSSeatbeltBackendConfiguration`, `WindowsJobBackendConfiguration` and
  `WindowsAppContainerBackendConfiguration`. Keyword constructor arguments are
  removed; the Kubernetes `node_selector` is frozen into a read-only mapping.
- Remote: `RemoteServer` takes a `RemoteServerConfiguration`, `RemoteBackend` a
  `RemoteBackendConfiguration` and `resolve_unreconciled_session()` an
  `UnreconciledSessionResolution`. `RemoteAdmission` advances to contract version 3:
  `admit()` takes one `RemoteAdmissionRequest`.
- Conformance checks in `isolattice.testing` each take one validated request model
  (`ArtifactStoreCheck`, `AuthenticatorCheck`, `PlacementStrategyCheck`,
  `RedactorCheck`, `PolicyValidatorCheck`, `BackendResolverCheck`). The OpenTelemetry
  sinks take `OpenTelemetryMetricsConfiguration` and
  `OpenTelemetryTracingConfiguration`.
- `tests/unit/test_public_api_contract.py` fails when an exported operation takes
  more than one input or `**kwargs`, lacks annotations, or drifts from the export
  tables in the public API specification, and when the package gains a runtime
  import cycle.

## 0.3.1

- Show the Production/Stable status badge in the README published on PyPI.

## 0.3.0

- Release 0.3.0 with the Production/Stable classifier.
- Enforce exclusive remote journal ownership with an OS file lock acquired
  before reconciliation and held until shutdown completes every owned cleanup.
- Require private local journal storage, reject links and special files, and
  validate SQLite sidecars and Windows ACLs before opening.
- Advance backend contracts to version 3: journal original resource and boundary
  identities before preparation completes, and reconcile restarted sessions only
  from that durable evidence; ambiguous or replaced resources remain untouched.
- Journal an allocation intent before every Docker, Podman and Kubernetes resource
  request and its identity once returned, so interrupted preparations reconcile
  confirmed resources and keep uncertain allocations unreconciled.
- Version the remote journal schema and refuse any journal with another schema
  instead of migrating it; configure a new journal file after a schema change.
- Add `unreconciled_sessions()` and `resolve_unreconciled_session()` for audited
  offline resolution after an operator verifies release; neither touches backend
  resources.
- Track in-flight instance admissions through shutdown, retain uncertain
  resources and claims, and permit explicit cleanup retries.
- Advance extension contracts to version 2 for retry-safe backend and resource
  cleanup; audit unpinned extensions before upgrading.
- Verify termination reports by boundary identity and preserve acknowledged
  release progress across recovery attempts.
- Bound termination diagnostics and keep arbitrary backend error messages out
  of report notes while retaining failure causes.
- Reconcile unknown remote admissions with owner-scoped journal evidence.
- Retain one bounded-wait cleanup task per remote session, isolate expired-session
  maintenance and journal verified release before final closure.
- Reconcile container resources only after verified boundary release; pin observed
  Kubernetes claim UIDs and Podman pod IDs for cleanup.
- Update the FastAPI test client and Hypothesis dependencies, and document the
  HTTPX2 URL-cache secret-handling limitation.
- Track remote server startup through shutdown and retain failed listener or
  journal cleanup for retry.
- Redact backend error messages and report notes from remote responses and
  journals; nested cleanup uncertainty prevents unsafe failover.
- Retain in-flight checkpoint transfers, artifact staging and journal workers
  through cancellation and shutdown; failed cleanup remains retryable.
- Revise the README and document unimplemented capabilities as proposed
  enhancements.
- Added live PyPI download badges to the README and documentation home page.

## 0.1.1

- Simplified public architecture diagrams and lifecycle explanations while
  retaining integration contracts and security limitations.
- Documented upstream Agent Skills separately from Python extras.
- Updated compatible build, documentation and development dependencies.
- Removed automated PyPI publishing and documented manual release preparation.

## 0.1.0 and subsequent source development

The entries below combine the 0.1.0 release with later changes on the source
branch. Some of those changes are not present in the published 0.1.1 release.

- Architecture and repository foundation for Isolattice.
- Documentation, example specifications, coding-agent workflows and validation.
- Async runtime and a rootless Podman backend.
- Bounded output, cancellation, owned container cleanup and Hypothesis properties.
- Enforced per-execution cgroup v2 memory/swap, exact CPU quota and task limits,
  gated on delegated controllers, inspected settings and pre-workload kernel checks.
- Explicit rootful-engine opt-in; no automatic engine fallback.
- Cancellation interrupts cooperative allocation/startup; control-process spawn
  and I/O share one deadline.
- `TerminationPolicy.cleanup_deadline` bounds when `wait()`, `cancel()` and
  `close()` return after a stop, timeout or completion. Expiry raises an
  `unknown`-state `TerminationVerificationError`; unfinished cleanup stays owned
  and logged rather than being abandoned silently.
- `WindowsJobBackend`: suspended Job Object assignment, verified
  committed-memory, CPU-rate and active-process limits, denied breakaway,
  descendant termination and kill-on-close. Not a security boundary.
- Backend sessions receive a `workload_exited` hook so descendants holding
  inherited output pipes cannot stall completion.
- Eight CLI examples (six Podman, two Windows) with exhaustive live coverage and
  bounded live OOM, task-denial, CPU-throttling and cgroup-write-denial tests.
- Instance budgets (`SandboxConfig` aggregate CPU, memory and process limits),
  capped scratch space, persistent workspaces and validated workspace snapshot
  archives with SHA-256 manifests and safe extraction.
- Podman: rootful pod-based instance budgets, scratch tmpfs, workspace volumes
  and snapshots, and CRIU checkpoints restored into a new instance (rootful
  only, LIMITED). Includes a delegated rootless Podman machine service script.
- `LinuxNamespaceBackend`: user, mount, PID, network, IPC, UTS and
  cgroup namespaces; read-only pivoted root; uid 65534 without capabilities;
  `no_new_privs`, seccomp and Landlock; delegated cgroup v2 budgets; verified
  `cgroup.kill` termination. Verified live on WSL 2.
- `MacOSSeatbeltBackend`: a trusted launcher applies a deny-default Seatbelt
  profile with `sandbox_init`, denying network access, process creation, Mach
  services and access outside the read-only paths, scratch directory and
  workspace. Each execution is one process identified by PID and start time,
  supervised with kqueue and killed when the caller exits; discovery re-verifies
  every denial. Verified live on macOS 15 and 26, Apple silicon and Intel.
- `WindowsAppContainerBackend`: a per-instance LPAC profile, a
  private ACL-protected directory, nested instance and execution Job Objects,
  optional read-only grants and workspace snapshots. Verified live denial of
  network, user files, registry writes, host processes, scheduled tasks and WMI.
- `DockerBackend` for one explicit Docker API endpoint: read-only
  root, no network, UID 65534, no capabilities, verified cgroup limits and
  owned removal. Verified against Docker Engine and Podman's Docker-compatible
  API.
- `KubernetesBackend`: owned Pods in an explicit namespace,
  restricted security contexts, kernel-verified memory/CPU limits and
  UID-preconditioned deletion. Optional owned NetworkPolicies with an in-Pod
  startup canary enforce deny-all or CIDR/protocol/port egress allowlists.
  The CNI and cluster policy administration remain trusted; verified on kind.
- Separate `SandboxPolicy.startup_timeout` bounds boundary allocation and verified
  startup; the workload execution deadline begins after backend launch.
- `WindowsJobBackend(restricted_token=True)`: low-integrity restricted token
  with Administrators deny-only and no privileges; hardening, not isolation.
- Podman container root snapshots: pause-consistent export of a running
  execution's writable root, verified import into a new instance and removal
  of the imported image on close.
- `SandboxPolicy.scratch_inodes` caps the scratch tmpfs inode count on the Linux
  namespace backend and Docker Engine; Podman, Docker API via Podman and
  Kubernetes reject it.
- `ExecutionRequest.shell()` and `ExecutionRequest.python()` build inline-script
  requests whose extra arguments are positional parameters, and
  `inherit_environment()` forwards an explicit allowlist of host variables. Verified
  live over rootless Podman and the Windows Job Object backend.
- `SandboxPool` runs requests on a bounded set of instances with ordered `map()`,
  bounded waiters and replacement of unhealthy instances, and `run_supervised()`
  restarts crashed or timed-out workloads under a `RestartPolicy` only after verified
  termination, emitting `execution.restarting`. Verified live over rootless Podman.
- Detached, daemonized and respawning descendants and `multiprocessing` pools are
  shown to die with the boundary in live tests on the Linux namespace, Windows Job
  Object and Podman backends. The Linux backend now exposes `/dev/shm` as a link to
  the sandbox's bounded private `/tmp`, so POSIX semaphores and `multiprocessing`
  work inside it.
- Policy configuration and customization: `PolicyValidator` baselines run by
  `Sandbox(policy_validators=...)` and fail closed, strict `TomlConfigurationProvider`
  and `MappingConfigurationProvider`, `select_backend()` with an injectable
  `BackendResolver`, versioned `ExtensionPoint` contracts checked at class
  definition and allowlisted `load_trusted_plugin()`. Verified live over rootless
  Podman.
- Optional `isolattice[otel]` integration records lifecycle event counts, execution
  durations by outcome and sandbox lifetimes through an injected OpenTelemetry meter
  without exporting IDs, event details or workload data, and
  `OpenTelemetryTracingEventSink` turns instances and executions into nested spans
  carrying only the backend and random IDs. Verified live over rootless Podman.
- Optional `isolattice[fastapi]` extra supports a live-tested FastAPI lifespan
  example with an injected backend and a fixed, non-user-controlled command.
- Optional `isolattice[signing]` extra signs snapshot and checkpoint manifests
  with caller-owned Ed25519 keys; restoring signed artifacts requires an
  explicitly trusted verifier.
- Hosted CI runs the core suite on Ubuntu, Windows and macOS (x64 and arm64,
  Python 3.12 to 3.15), ten Linux distributions and three BSDs, plus live jobs
  for Podman (rootless, rootful, CRIU, SSH), Docker Engine, kind, Linux
  namespaces, macOS Seatbelt and Windows Job Object and AppContainer.
- Every backend is selected by constructing it and passing it to
  `Sandbox(backend=...)`. Containers, Pods, namespaces and AppContainers share
  the host or node kernel, so kernel, engine, runtime or cluster exploits are
  out of scope; Windows Job Objects are containment only, not a security
  boundary.
- Optional `isolattice[remote]` service: `RemoteServer` serves one backend to
  token-authenticated, owner-scoped `RemoteBackend` clients over HTTP and a
  WebSocket, with TLS required beyond loopback and optional mutual TLS. Sessions
  have server-side leases, idempotent creation journaled in SQLite and
  reconciliation of owned resources after a crash through `Backend.reconcile`
  (Podman, Docker and Kubernetes). Clients place sessions by free capacity and
  fail over only on definitive rejection. Verified live over rootless Podman.
- Remote placement strategies: least-loaded, priority, round-robin,
  lowest-latency and caller-supplied `PlacementStrategy` implementations.
- Kubernetes: an explicit `service_account` (its token is never mounted),
  `node_selector` placement and an operator RBAC manifest.
- Observability: a hash-chained, HMAC-keyed JSON Lines audit log with
  `verify_audit_log`, bounded `RecordingEventSink` retention, fan-out and
  redacting event sinks, `SecretRedactor` and `RegexRedactor` for captured and
  streamed output, and `Sandbox.diagnostics()`.
- `ExecutionHandle.pause()` and `resume()` freeze and thaw a whole boundary
  through the Linux cgroup freezer and the Podman and Docker engine pause
  (cgroup v2 or rootful), reported as `Capability.PAUSE`. Termination resumes a
  paused boundary before stopping it.
- Docker Engine workspaces and snapshots: an owned local `/workspace` volume
  re-verified in every container, an opt-in writable root, workspace export and
  import through a never-started hardened helper container with ownership and
  modes normalized, and pause-consistent root snapshots restored as owned
  images. Closing removes the helper, volume and image and verifies each is gone.
  Podman's Docker-compatible API refuses them. Verified live on Docker Engine.
- Custom remote authenticators: `RemoteServer` refuses an owner that is not a 1
  to 128 character string and fails closed when an `Authenticator` raises;
  `isolattice.testing.check_authenticator` checks implementations, and example 14
  runs a signed expiring-token authenticator against rootless Podman.
- Kubernetes Jobs: `KubernetesBackend(workload="job")` runs each execution as a
  single-attempt `batch/v1` Job whose admitted controls and controller-owned Pod
  are verified, releases the Job (foreground, by UID) before its Pods, owns the
  NetworkPolicy by the Job, and reconciles orphaned Jobs first. The operator RBAC
  manifest grants Job access. Verified live on kind under the operator identity.
- Kubernetes workspaces: `KubernetesBackend(workspace_bytes=...)` gives each
  instance one owned `ReadWriteOnce` PersistentVolumeClaim, validated after
  admission and mounted at `/workspace` in every Pod with `fsGroup: 65534`. Close
  deletes it by UID after the Pods and waits for its absence; `reconcile` releases
  orphaned claims. Capacity, durability and volume reclamation are trusted to the
  StorageClass and CSI driver. Verified live on kind with local-path.
- Capability preferences: `SandboxPolicy.preferred_capabilities` scores backend
  selection and refuses unmet preferences unless `accept_unmet_preferences` is
  set; `disabled_capabilities` turns off snapshots, checkpoints and pause. Reports record
  `observed_at`, resolvers refuse evidence older than `max_evidence_age`, and
  `policy_compatibility` explains every mismatch.
- `Sandbox.health()` reports discovery failures instead of raising, and
  `Sandbox(max_instances=...)` bounds concurrent instances per owner.
- `ResourceController` is an injectable admission extension point;
  `QuotaResourceController` enforces per-tenant instance, memory, CPU and process
  quotas from what policies permit and releases a claim only after verified
  cleanup (`SandboxQuotaError`).
- `ExecutionHandle.usage()` reads current `ResourceUsage` from the boundary:
  Podman engine statistics, the Linux cgroup and Windows Job accounting
  (Job Objects and AppContainer), proxied by the remote client. Verified live on
  each. Backends report it as the new `Capability.RESOURCE_MONITORING`; Docker,
  Kubernetes and macOS report it unsupported.
- `shutdown_on_signals()` turns SIGINT, SIGTERM and SIGHUP (SIGINT and SIGBREAK
  on Windows) into cancellation of an owned block, so sandboxes clean up and cleanup
  failures still surface. A SIGKILL or `TerminateProcess` cannot be handled;
  boundary teardown on parent death remains each backend's guarantee.
- Checkpoints: `checkpoint(key, leave_running=False)` stops the workload as part
  of the dump so a restore moves it rather than copying it. Manifests record the
  engine, kernel, architecture, OCI runtime and image, and Podman refuses a
  restore into an incompatible environment. Whole process trees, inherited
  descriptors and tmpfs files are restored. With crun, established TCP
  connections are dumped and closed on restore; runc cannot close them, so a
  checkpoint of a workload holding one fails, and runc restores leave loopback
  down. Verified live on rootful Podman with crun and runc.
- Remote checkpoints: `RemoteBackend` proxies checkpoint and restore (bounded at
  16 GiB), so a running workload can move between servers. The live test uses two
  servers over one engine, so it is not cross-host evidence.
- Artifact stores list and delete keys (`Sandbox.list_artifacts`,
  `delete_artifact`), and `Sandbox(artifact_secrets=...)` refuses to publish a
  snapshot or checkpoint containing a configured secret. Encoded or compressed
  secrets are not detected.
- Fixed: a Podman container stopped by a checkpoint is observed as exited rather
  than unknown, and restores no longer pass `--tcp-established` with `--name`,
  which Podman refuses. `--tcp-established` and `--tcp-close` are passed only to
  crun, because runc's restore rejects `--tcp-close`.
- Examples for Starlette, plain asyncio services, Jupyter, ML training, data
  processing, LLM-generated code, background workers, multi-tenant quotas, a code
  runner service, failover and a complete production service, all run against a
  real engine.
- `scripts/compatibility_matrix.py` generates the tested-platform matrix from the
  CI workflow, and live jobs publish a skipped-evidence step summary.
- `SandboxPolicy.workspace_bytes` caps a Podman workspace: the volume is a
  size-capped tmpfs held mounted by an owned infra pod with networking disabled,
  and every execution verifies the volume options before it starts. Data lives in
  host memory. Other backends refuse it. Verified live on rootless and rootful
  Podman.
- Workspace checkpoints: an instance with a workspace can checkpoint its
  executions; the volume is excluded from the archive, and the restore checks
  that the archived spec mounts exactly this instance's workspace, so the
  checkpoint restores only into the instance that took it.
- `SandboxInstance.restore(CheckpointRestoreRequest(key, keep_connections=True))` keeps established TCP
  connections alive across a move on crun. The source container must be gone
  (checkpoint with `leave_running=False`); runc is refused with
  `SandboxCapabilityError`. Proxied by the remote service. Verified live on crun.
- `tests/integration/test_production_hardening.py` runs the production examples
  under `-X dev -W error` with a scrubbed environment and a canary secret,
  inspecting every container Podman creates.
- Rootless instance budgets and rootless checkpoints (CRIU needs host root to
  restore network namespaces), merging a checkpoint into an already running
  process (CRIU always creates a new process tree), keeping TCP connections on
  runc and an independent third-party security review are not implemented.
- Bind mounts: `SandboxPolicy(mounts=(BindMount(...),))` on Podman binds
  symlink-resolved host directories or files `nosuid,nodev`, read-only and
  `noexec` by default, verified by container inspection. Other backends and the
  remote protocol report `BIND_MOUNTS` unsupported and fail closed.
- Podman `network=ENABLED` uses the engine's rootless user-mode network or
  `bridge` when rootful; the mode and the absence of published ports are verified.
- `SandboxPolicy.egress_proxy` injects `HTTP(S)_PROXY` variables and requires an
  allowlist rule covering the literal-IP proxy, so egress is enforced, not advisory.
- Node-based Markdown tooling is installed globally rather than in the repository.
