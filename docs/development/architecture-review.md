# Architecture review

This is the current assessment of what Isolattice implements, what it does not,
and the risks that remain. The numbered [architecture documents](../architecture/01-project-overview.md)
describe the public architecture and contributor contracts; the
[decision records](../architecture/22-architecture-decision-records.md) hold the
decisions.

## Qualification status

!!! warning "Shared-kernel boundaries"
    Container, namespace and AppContainer backends share the host or node kernel,
    so kernel, engine, runtime and cluster exploits are outside the threat model.
    The Windows Job Object backend is containment only, not a security boundary.
    No backend is certified for hostile multi-tenant workloads. Each backend is
    selected explicitly by constructing it. Live tests run on every push in
    hosted CI and on the maintainer's machines (Podman 6.1.4 rootless and
    rootful, Docker Engine, kind, WSL2 Ubuntu 24.04 and Windows 11); see
    [tested platforms](../reference/tested-platforms.md). They are evidence only
    for those configurations. Independent security review and adversarial
    testing by a third party are not done.

## Implemented scope

**Core runtime.** Async-only `Sandbox` and `SandboxInstance` ownership,
`run`/`start`/`stop`/`kill`/`close`, execution handles with bounded
stdout/stderr streaming and truncation flags, timeouts and cancellation.
Capability discovery reports SUPPORTED, LIMITED or UNSUPPORTED with evidence,
and `required_capabilities` fail closed.

**Termination.** Verified, identity-based termination of a whole boundary
(container, cgroup, Job Object, Pod) with graceful, forced, verification and
release phases. `cleanup_deadline` bounds how long the caller waits; on expiry
`TerminationVerificationError` reports an unknown state, the instance keeps
ownership of unfinished cleanup and reports it through `LATE_CLEANUP_*` events.
UNKNOWN is never reported as terminated.

**Backends.**

| Backend | Boundary | Notes |
| --- | --- | --- |
| `PodmanBackend` | Container (pod for instance budgets) | Rootless by default; rootful needs `allow_rootful=True`. Clears the image environment. Network isolation is LIMITED |
| `DockerBackend` | Container | Docker Engine API client; live-tested against the hosted runner's Docker Engine and Podman's Docker-compatible API. Workspaces and snapshots need Docker Engine. Keeps the image environment, so environment isolation is LIMITED |
| `KubernetesBackend` | One Pod per execution | Restricted security context, UID-preconditioned deletion; optional owned NetworkPolicy with in-Pod enforcement probe; live-tested on kind |
| `LinuxNamespaceBackend` | User/PID/mount/network/IPC/UTS namespaces and a delegated cgroup v2 leaf | Read-only pivoted root, Landlock and seccomp where available; live-tested in WSL 2 |
| `MacOSSeatbeltBackend` | One process under a deny-default Seatbelt profile | Process creation and network denied; same user and host kernel; live-tested on macOS 15 and 26 |
| `WindowsJobBackend` | Job Object | Containment and limits only; not a security boundary. Optional low-integrity restricted token. Cannot restrict networking |
| `WindowsAppContainerBackend` | AppContainer (LPAC by default) plus Job Object | Per-instance profile and ACL grants; no network capability |
| `RemoteBackend` | Owner-scoped remote session on an explicitly configured `RemoteServer` | Token-authenticated service; heartbeat leases, durable idempotency and reconciliation; deployment and TLS trust remain caller responsibilities |

**Resources.** Per-execution memory, CPU and process limits on Podman, Linux,
Windows Job Object and AppContainer; instance budgets on rootful Podman (pod),
Linux (cgroup) and Windows; scratch-space limits.

**Artifacts.** Persistent workspaces and workspace snapshots on Podman, Docker
Engine, `LinuxNamespaceBackend`, `MacOSSeatbeltBackend` and `WindowsAppContainerBackend`;
whole-container snapshots on Podman and Docker Engine; CRIU execution checkpoints and restore on rootful Podman
only. Isolattice writes manifests and re-verifies size and SHA-256 after every
fetch, so stores never vouch for integrity. Optional Ed25519 signatures
authenticate manifests against caller-configured trusted public keys.
`LocalArtifactStore` and `S3ArtifactStore` (conditional writes that never
overwrite a key) are implemented.

**Pause and resume.** `ExecutionHandle.pause()` and `resume()` freeze a whole
boundary through the Linux cgroup freezer or the Podman and Docker engine pause
(cgroup v2 or rootful); every other backend reports `PAUSE` unsupported, and the
remote protocol does not carry it. Termination resumes a paused boundary first.

**Extension points.** `Backend`, `BackendSession`, `TerminationDriver`,
`CommandRunner`, `ArtifactStore`, `ArtifactSigner`, `ArtifactVerifier`,
`EventSink`, `Redactor`, `Authenticator`, `RemoteAdmission`, `PlacementStrategy` and
`ResourceController` are
abstract base classes.
Instances are passed explicitly; nothing is discovered automatically.
Lifecycle events never carry workload output, environment values or secrets.

## Release status and planned enhancements

The source metadata uses the Production/Stable development-status classifier;
the published PyPI 0.1.1 release remains Beta. This status does not certify
every backend, configuration or workload. No backend is certified for hostile
multi-tenant workloads, and an independent third-party security review has not
been completed.

The following enhancements are proposed, not implemented, and have concrete
dependencies:

- **Live-process restore** needs a mechanism other than CRIU's current restore,
  which creates a new process tree. The existing API does not claim in-place
  restore.
- **Rootless checkpoints** need a supported, verified privilege model for CRIU
  namespace restore. Rootless Podman currently reports `CHECKPOINTS` unsupported.
- **TCP preservation on runc** needs compatible upstream runtime support or a
  separately validated restore path. The current implementation keeps
  connections only with crun and refuses the option on runc.

No delivery date is committed for these items. Implemented deployment-hardening
tests are evidence about the exercised rootless Podman examples, not a substitute
for the external review or hostile-workload qualification.

## Not implemented or limited

The [feature ledger](../development/feature-coverage.md) tracks feature-level
status and evidence. Important remaining limits include:

- Remote placement supports least-loaded, priority, round-robin, lowest-latency
  and caller-supplied strategies over capability-aware endpoints, and fails over
  only when a request is definitively rejected. Accepted sessions never fail
  over; a caller moves a running workload explicitly with a stopping checkpoint
  restored on another server. Remote snapshot transfer is not implemented.
- Framework integrations are runnable examples composed from the public API
  (FastAPI, Starlette, asyncio services, Jupyter, ML, data processing, LLM code
  and background workers); the core has no framework adapters.
- Observability includes lifecycle events, structured logs, an optional
  OpenTelemetry event counter, a hash-chained audit log, bounded in-memory event
  retention, caller-configured output redaction, runtime diagnostics and
  OpenTelemetry metrics and tracing sinks. The audit log is single-writer,
  and removal of trailing records is detectable only against an externally
  stored digest.
- Kubernetes Jobs are single-attempt (one Pod, no retries). Workspaces are owned
  ReadWriteOnce PersistentVolumeClaims whose capacity, durability and reclamation
  are trusted to the StorageClass and CSI driver. ServiceAccount
  tokens are never mounted; RBAC evidence is the least-privilege operator
  identity. Kubernetes allowlists require a trusted enforcing CNI and an in-Pod
  probe.
- Kubernetes, Windows Job Objects and Podman's Docker-compatible API do not
  support snapshots, and only Kubernetes with an owned claim size supports
  workspaces among them. Support on other backends does not imply support on
  these. Workspace disk quotas (`workspace_bytes`) are enforced only on Podman, as
  a tmpfs in host memory.
- Checkpoints use CRIU on explicitly rootful Podman only. They restore whole
  process trees with inherited descriptors and tmpfs files, and refuse an
  incompatible recorded environment, but the CRIU version is not compared.
  Established TCP connections are closed on restore with crun unless
  `keep_connections=True` keeps them, and refused at checkpoint with runc.
  Workspace checkpoints restore only into their own instance. Nothing restores
  into a live process, and rootless Podman checkpoints are unsupported.
- Capability preferences, evidence freshness, health and per-owner instance
  limits, and per-tenant quotas through `ResourceController` are admission
  controls; quotas count what policies permit, not measured use.
- `shutdown_on_signals` handles catchable signals only; a SIGKILL or
  `TerminateProcess` leaves cleanup to each backend's parent-death guarantee.
- Arbitrary device and mount controls, general-purpose proxying and automatic
  secret discovery are not implemented; redaction covers only values and patterns
  the caller configures. No backend is certified for
  hostile multi-tenant workloads.

Any new subsystem still requires architecture review and approval before runtime
implementation.

## Open risks

- **Shared kernel.** Container and namespace backends share the host kernel; a
  kernel exploit defeats them. Isolattice does not claim protection against
  kernel compromise.
- **Configuration variance.** Rootless Podman, cgroup delegation, Landlock and
  seccomp availability, CNI behavior and Windows policies vary by host. Capability
  reports reflect what was probed, not every host.
- **Network.** Windows Job Objects cannot restrict networking. Kubernetes needs a
  probe image and trusted enforcing CNI for deny-all or CIDR/protocol/port
  allowlists; cluster-scoped policies and policy administration remain trusted.
  Podman and Kubernetes report network isolation as LIMITED.
- **Windows Job Object.** Filesystem, registry, network and system services stay
  reachable; it contains processes but does not isolate them.
- **AppContainer.** Shares the session and desktop with the caller; broker and
  WMI escape paths need ongoing review.
- **Stalled operations.** `cleanup_deadline` bounds the caller, not a stalled
  kernel, engine or uncooperative backend; such cleanup stays owned and is
  reported late.
- **Kubernetes verification.** API deletion is not proof that the node runtime
  is empty; node loss leaves the outcome unknown.
- **Artifacts.** Signatures protect manifest authenticity only when callers
  configure trusted public keys and require signatures. Key custody, rotation
  and signer authorization remain caller responsibilities. Snapshot capture is
  not atomic with respect to a running workload, and checkpoints contain process
  memory that may hold secrets.
- **Docker API.** Live-tested against the hosted runner's Docker Engine and
  Podman's Docker-compatible API; Docker Desktop is not tested. Workspace volumes
  and writable layers have no quota.

## Open decisions

Strict profile defaults, instance reuse and concurrency semantics, Linux helper
and delegation model, Seatbelt's undocumented API compatibility, Windows broker
restrictions, Kubernetes verification authority, remote deployment trust,
signing-key rotation and signer authorization, and checkpoint compatibility.

## Evidence

- Unit and Hypothesis tests cover contracts and failure handling with test
  doubles; they prove no isolation.
- Live suites exercise Podman (rootless, delegated rootless and rootful), the
  hosted runner's Docker Engine, Kubernetes on kind,
  Linux namespaces in WSL 2, Windows
  Job Object and AppContainer, and S3 storage against RustFS. Every runnable
  example is executed by its backend's live suite.
- Hosted CI runs lint, type checking, the core suite on Linux, Windows, macOS
  and the BSDs, and every live backend job on each push; see
  [tested platforms](../reference/tested-platforms.md).

See [testing](testing.md) and [feature coverage](feature-coverage.md).
