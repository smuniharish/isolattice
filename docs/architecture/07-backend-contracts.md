# 07. Backend contracts

## Overview

A backend turns a `SandboxPolicy` into owned, identity-bound execution boundaries. The
runtime owns ordering, admission, deadlines, output streaming, artifact integrity and
error composition; the backend owns enforcement and observation. Every extension
point is an abstract base class, constructed by the application and passed
explicitly. There are no entry points, plugin registries or automatic discovery.

![Runtime and backend session interaction for one execution](../assets/diagrams/backend-session-sequence.png)

## Backend

```text
class Backend(ABC):
    async discover() -> BackendReport
    async prepare(PreparationRequest(policy, sandbox_id), /) -> BackendSession
    async reconcile(ReconciliationRequest(sandbox_id, policy), /) -> tuple[TerminationReport, ...]
    # durable recovery
    async prepare_recoverable(RecoverablePreparationRequest(policy, sandbox_id, recovery), /)
    async reconcile_recoverable(RecoverableReconciliationRequest(sandbox_id, policy, recovery), /)
```

Every backend operation takes exactly one immutable, validated request object from
`isolattice.backend` as a positional-only argument (`Backend` contract version 4,
`BackendSession` contract version 5). Request
fields keep the order of the former parameters, and implementations may name the
parameter freely.

`discover()` returns capability evidence for the current host. `prepare()` validates
the policy, rejects anything it cannot enforce with `SandboxCapabilityError`, and
returns a session that owns instance-wide resources such as a workspace or instance
budget.

An ordinary preparation error must leave no allocated resources. If cleanup of a
partially allocated session fails, the backend raises `BackendPreparationError`
with that session and the cleanup error, grouped with the original failure.
When acceptance is unknown without a session, it raises
`TerminationVerificationError`; the owner retains the claim until
`reconcile()` verifies release by the original sandbox identity. A backend
that cannot reconcile must report that limitation, not imply success.

## BackendSession

```text
class BackendSession(ABC):
    backend_name: str
    workspace_path -> str | None                        # default None
    async create_boundary(BoundaryCreationRequest(execution, sandbox_id, execution_id, register)) -> Boundary
    async start_boundary(BoundaryStartRequest(boundary, execution)) -> asyncio.subprocess.Process
    async workload_exited(boundary) -> None
    async exit_code(ExitCodeRequest(boundary, client_exit_code)) -> int
    async terminate(BoundaryTerminationRequest(boundary, policy, force_requested)) -> TerminationReport
    async close() -> None                               # default no-op
    # optional; the defaults raise SandboxCapabilityError
    async export_workspace(WorkspaceExportRequest(destination)) / import_workspace(WorkspaceImportRequest(source))
    async checkpoint(BoundaryCheckpointRequest(boundary, destination, leave_running))
    async restore_boundary(BoundaryRestoreRequest(source, sandbox_id, execution_id, register, keep_connections)) -> Boundary
    async snapshot_boundary(BoundarySnapshotRequest(boundary, destination)) / import_root(RootImportRequest(source))
```

Contract rules:

- `create_boundary` allocates an unstarted boundary and calls `register` as soon as
  the backend may have accepted the allocation, including when it is cancelled, so
  the runtime can always clean it up.
- `start_boundary` returns the attached client process with stdout and stderr pipes,
  and stdin when the request supplies input. A failed start reaps any local client
  it did not return.
- `workload_exited` ends the boundary when descendants could hold inherited output
  pipes, so draining reaches end of file.
- `exit_code` returns the authoritative workload exit code, not the client's.
- `terminate` stops, verifies emptiness and releases the boundary, usually through
  `terminate_boundary()`. It raises `TerminationVerificationError` when it cannot
  verify the result.
- `close` runs after every boundary was terminated. Successful closure is
  idempotent; a failure retains resource identity and permits an explicit retry.
- Optional features fail closed: the base class raises `SandboxCapabilityError`.

`Boundary` is a mutable dataclass holding `boundary_id`, `name`, `sandbox_id`,
`execution_id`, `start_requested`, `restore_source` and identity-bound
`termination_progress`. Backends using the shared termination engine pass that
progress on every retry.

## Supporting extension points

| Class | Methods | Purpose |
| --- | --- | --- |
| `TerminationDriver` | `observe()`, `signal(*, force)`, `remove()`, `exists()` | Identity-bound control used by `terminate_boundary()`; see the [termination engine](11-termination-engine.md) |
| `CommandRunner` | `spawn(CommandRequest)` | Starts engine clients for Podman, Docker and Kubernetes; `SubprocessRunner` is the default |
| `ArtifactStore` | `publish`, `fetch(..., max_bytes)`, `exists`, `delete` | Stores snapshots and checkpoints; see [snapshots](13-snapshot-architecture.md) |
| `EventSink` | `emit(event)` | Receives redacted lifecycle events; see [observability](18-observability.md) |
| `PolicyValidator` | `validate(policy)` | Organisation baseline checked by `Sandbox.create()` before backend work; can only refuse |
| `ConfigurationProvider` | `policy(PolicyLookupRequest)`, `names()` | Supplies named policies; `TomlConfigurationProvider` parses strictly |
| `BackendResolver` | `resolve(ResolutionRequest)` | Chooses among discovered backends for `select_backend()`; advisory only |

Every extension point derives from `ExtensionPoint` and has a `contract_version`.
An implementation that pins a different version is refused when its class is
defined. `load_trusted_plugin()` imports an implementation by reference only when
the reference is on the caller's explicit allowlist.

A custom `CommandRunner` can wrap engine clients, for example to add auditing or to
reach an engine through a trusted tunnel. It receives argv vectors and must not
interpret them through a shell.

## Built-in backends

| Class | `backend_name` | Boundary |
| --- | --- | --- |
| `LinuxNamespaceBackend` | `linux-namespaces` | Namespaces and a delegated cgroup |
| `MacOSSeatbeltBackend` | `macos-seatbelt` | One process under a Seatbelt profile |
| `WindowsJobBackend` | `windows-job` | A Job Object |
| `WindowsAppContainerBackend` | `windows-appcontainer` | An AppContainer process in a Job Object |
| `PodmanBackend` | `podman` | A labelled container |
| `DockerBackend` | `docker` | A labelled container through the Docker API |
| `KubernetesBackend` | `kubernetes` | One Pod per execution |

The seven built-in backends ship with the package. See the
[backend guides](../backends/linux.md) and the
[custom backend guide](../guides/custom-backend.md).
