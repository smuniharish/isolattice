# 03. Public API specification

## Principles

- Everything importable from `isolattice` is listed in `isolattice.__all__`; names not
  listed there are private.
- Execution and lifecycle operations are `async`; there is no synchronous execution
  API. Models are frozen dataclasses validated on construction (`TypeError` or
  `ValueError`).
- Owners are async context managers. Leaving the context stops and verifies every
  owned boundary.
- Optional features that a backend cannot provide raise `SandboxCapabilityError`;
  they never succeed as no-ops.
- Every public operation takes at most one explicit input object: a validated,
  frozen request or configuration model. There are no variadic or `**kwargs`
  business inputs. `tests/unit/test_public_api_contract.py` enforces this for every
  exported callable; its allowlist names each justified exception.

The generated reference is in the [API section](../api/index.md); this page is the
architectural contract.

## Exports

| Group | Names |
| --- | --- |
| Runtime | `Sandbox`, `SandboxConfiguration`, `SandboxInstance`, `ExecutionHandle` |
| Pools and supervision | `SandboxPool`, `SandboxPoolConfiguration`, `ExecutionBatchRequest`, `RestartPolicy`, `run_supervised`, `SupervisedExecutionRequest`, `SupervisedResult`, `FailedAttempt` |
| Shutdown | `ShutdownSignals`, `ShutdownSignalsConfiguration`, `default_shutdown_signals`, `shutdown_on_signals` |
| Quotas | `ResourceController`, `QuotaResourceController`, `QuotaConfiguration`, `QuotaUsageRequest`, `ResourceClaim`, `ResourceClaimRequest`, `ResourceUsage` |
| Configuration and resolution | `PolicyValidator`, `BaselinePolicyValidator`, `BaselinePolicyConfiguration`, `ConfigurationProvider`, `PolicyLookupRequest`, `MappingConfigurationProvider`, `MappingConfigurationProviderConfiguration`, `TomlConfigurationProvider`, `TomlConfigurationProviderConfiguration`, `policy_from_mapping`, `BackendResolver`, `ResolutionRequest`, `CapabilityResolver`, `CapabilityResolverConfiguration`, `Candidate`, `PolicyRequirement`, `CompatibilityRequest`, `policy_compatibility`, `EvidenceFreshness`, `BackendSelectionRequest`, `select_backend` |
| Contracts | `ExtensionPoint`, `CONTRACT_VERSION`, `extension_points`, `PluginLoadRequest`, `load_trusted_plugin` |
| Policy and requests | `SandboxCreateRequest`, `SandboxPolicy`, `TerminationPolicy`, `ResourceBudget`, `NetworkAccess`, `EgressRule`, `BindMount`, `ExecutionRequest`, `ShellExecutionRequest`, `PythonExecutionRequest`, `CheckpointRequest`, `CheckpointRestoreRequest`, `SnapshotRequest`, `ContainerSnapshotRequest`, `CancellationRequest`, `EnvironmentInheritanceRequest`, `inherit_environment`, `TransportProtocol`, `DISABLEABLE_CAPABILITIES` |
| Results and reports | `ExecutionResult`, `OutputChunk`, `TerminationReport`, `BackendReport`, `Capability`, `CapabilityState`, `CapabilityEvidence` |
| Backends | `PodmanBackend`, `PodmanBackendConfiguration`, `DockerBackend`, `DockerBackendConfiguration`, `KubernetesBackend`, `KubernetesBackendConfiguration`, `LinuxNamespaceBackend`, `LinuxNamespaceBackendConfiguration`, `MacOSSeatbeltBackend`, `MacOSSeatbeltBackendConfiguration`, `WindowsJobBackend`, `WindowsJobBackendConfiguration`, `WindowsAppContainerBackend`, `WindowsAppContainerBackendConfiguration` |
| Backend extension | `Backend`, `BackendSession`, `Boundary`, `PreparationRequest`, `RecoverablePreparationRequest`, `ReconciliationRequest`, `RecoverableReconciliationRequest`, `BoundaryCreationRequest`, `BoundaryStartRequest`, `ExitCodeRequest`, `BoundaryTerminationRequest`, `BoundaryRestoreRequest`, `BoundaryCheckpointRequest`, `BoundarySnapshotRequest`, `WorkspaceExportRequest`, `WorkspaceImportRequest`, `RootImportRequest`, `RestoreEnvironmentRequest`, `RecoveryContext`, `RecoveryState`, `RecoveryBoundary`, `RecoveryResource` |
| Termination extension | `TerminationDriver`, `Observation`, `BoundaryState`, `DriverTerminationRequest`, `TerminationSignalRequest`, `TerminationProgress`, `terminate_boundary` |
| Command extension | `CommandRunner`, `CommandRequest`, `SubprocessRunner` |
| Artifacts | `ArtifactStore`, `ArtifactSigner`, `ArtifactSigningRequest`, `ArtifactVerifier`, `ArtifactPublication`, `ArtifactFetch`, `SignatureVerification`, `LocalArtifactStore`, `LocalArtifactStoreConfiguration`, `S3ArtifactStore`, `S3ArtifactStoreConfiguration`, `S3Credentials`, `ArtifactManifest`, `ArtifactSignature`, `ArtifactKind`, `ArtifactListRequest`, `ArtifactExistenceRequest`, `ArtifactDeletionRequest`, `validate_artifact_key` |
| Events | `EventSink`, `LoggingEventSink`, `LoggingEventSinkConfiguration`, `SandboxEvent`, `EventKind`, `FanOutEventSink`, `FanOutEventSinkConfiguration`, `RecordingEventSink`, `RecordingEventSinkConfiguration`, `RedactingEventSink`, `RedactingEventSinkConfiguration`, `AuditLogEventSink`, `AuditLogConfiguration`, `AuditLogVerification`, `AuditLogSummary`, `AuditLogError`, `verify_audit_log` |
| Redaction and diagnostics | `Redactor`, `RedactorConfiguration`, `RedactionRequest`, `OutputRedactionRequest`, `SecretRedactor`, `SecretRedactorConfiguration`, `RegexRedactor`, `RegexRedactorConfiguration`, `SandboxDiagnostics`, `InstanceDiagnostics`, `SandboxHealth` |
| Errors | `SandboxError`, `SandboxCapabilityError`, `SandboxStateError`, `SandboxBackendError`, `SandboxExecutionError`, `SandboxTimeoutError`, `SandboxTerminationError`, `TerminationVerificationError`, `SandboxArtifactError`, `SandboxQuotaError`, `BackendPreparationError` |
| Metadata | `__version__` |

Submodules export the following names; each operational entry point takes one
request or configuration object.

| Module | Names |
| --- | --- |
| `isolattice.testing` | `ConformanceError`, `check_artifact_store`, `ArtifactStoreCheck`, `check_authenticator`, `AuthenticatorCheck`, `check_backend_resolver`, `BackendResolverCheck`, `check_configuration_provider`, `ConfigurationProviderCheck`, `check_placement_strategy`, `PlacementStrategyCheck`, `check_policy_validator`, `PolicyValidatorCheck`, `check_redactor`, `RedactorCheck` |
| `isolattice.remote` (`remote` extra) | `RemoteServer`, `RemoteServerConfiguration`, `Authenticator`, `AuthenticationRequest`, `TokenAuthenticator`, `TokenAuthenticatorConfiguration`, `RemoteAdmission`, `RemoteAdmissionRequest`, `RemoteBackend`, `RemoteBackendConfiguration`, `RemoteEndpoint`, `PlacementStrategy`, `PlacementRequest`, `EndpointStatus`, `LeastLoadedPlacement`, `PriorityPlacement`, `PriorityPlacementConfiguration`, `RoundRobinPlacement`, `LowestLatencyPlacement`, `UnreconciledSession`, `UnreconciledSessionResolution`, `UnreconciledSessionsRequest`, `unreconciled_sessions`, `resolve_unreconciled_session` |
| `isolattice.otel` (`otel` extra) | `OpenTelemetryMetricsEventSink`, `OpenTelemetryMetricsConfiguration`, `OpenTelemetryTracingEventSink`, `OpenTelemetryTracingConfiguration` |
| `isolattice.signing` (`signing` extra) | `Ed25519ArtifactSigner`, `Ed25519SignerConfiguration`, `Ed25519ArtifactVerifier`, `Ed25519VerifierConfiguration` |

`tests/unit/test_public_api_contract.py` checks that these tables match each
module's `__all__` and that every exported operation takes at most one input, which
must be a frozen, self-validating request or configuration model documented under
`docs/api`. Scalars, mappings, collections, mutable or unvalidated dataclasses,
`*args` and `**kwargs` are rejected. The only exceptions are listed, each with a
reason, in the test: runtime-created handle constructors, parsers and validators of
untrusted serialized input, pure helpers on immutable models, and the two
runtime-produced handles (`Boundary` and `ExecutionResult`) that are passed back
to the operations that consume them.

## Runtime

```text
SandboxConfiguration(backend: Backend, artifact_store: ArtifactStore | None = None,
                     artifact_signer: ArtifactSigner | None = None,
                     trusted_artifact_verifiers: Mapping[str, ArtifactVerifier] = {},
                     require_signed_artifacts: bool = False,
                     event_sink: EventSink | None = None,
                     staging_directory: PathLike | None = None,
                     policy_validators: Sequence[PolicyValidator] = (),
                     artifact_secrets: Sequence[str | bytes] = (),
                     max_instances: int | None = None,
                     resource_controller: ResourceController | None = None,
                     tenant: str = "default")
Sandbox(configuration: SandboxConfiguration, /)
  configuration: SandboxConfiguration     # property
  async __aenter__() / __aexit__()
  async discover() -> tuple[BackendReport, ...]
  diagnostics() -> SandboxDiagnostics
  async create(request: SandboxCreateRequest) -> SandboxInstance
  async list_artifacts(request: ArtifactListRequest) -> tuple[str, ...]
  async delete_artifact(request: ArtifactDeletionRequest) -> bool
  async close() -> None

SandboxInstance
  sandbox_id: str
  policy: SandboxPolicy
  workspace_path: str | None              # property
  pending_late_cleanups: int              # property
  async __aenter__() / __aexit__()
  async start(request: ExecutionRequest) -> ExecutionHandle
  async run(request: ExecutionRequest) -> ExecutionResult
  async snapshot(request: SnapshotRequest) -> ArtifactManifest
  async restore(request: CheckpointRestoreRequest) -> ExecutionHandle
  async stop() -> tuple[TerminationReport, ...]
  async kill() -> tuple[TerminationReport, ...]
  async close() -> None

ExecutionHandle
  execution_id: str
  output() -> AsyncIterator[OutputChunk]  # one consumer
  async wait() -> ExecutionResult
  async cancel(request: CancellationRequest) -> TerminationReport | None
  paused: bool
  async pause() -> None
  async resume() -> None
  async checkpoint(request: CheckpointRequest) -> ArtifactManifest
  async snapshot_container(request: ContainerSnapshotRequest) -> ArtifactManifest

SandboxPoolConfiguration(sandbox: Sandbox, size: int, policy: SandboxPolicy | None = None,
                         max_pending: int = 1024)
SandboxPool(configuration: SandboxPoolConfiguration, /)
  state: str                              # property
  instances: int                          # property
  async __aenter__() / __aexit__()
  async open() -> None
  async run(request: ExecutionRequest) -> ExecutionResult
  async map(request: ExecutionBatchRequest) -> tuple[ExecutionResult, ...]
ExecutionBatchRequest(requests: Iterable[ExecutionRequest])   # frozen into a tuple
  async close() -> None

RestartPolicy(*, max_restarts: int = 3, initial_delay: float = 0.5,
              max_delay: float = 30, multiplier: float = 2,
              restart_exit_codes: frozenset[int] | None = None,
              restart_on_timeout: bool = True)
SupervisedExecutionRequest(runner: SandboxInstance | SandboxPool, execution: ExecutionRequest,
                           restart: RestartPolicy | None = None)
async run_supervised(request: SupervisedExecutionRequest) -> SupervisedResult

PolicyValidator.validate(policy: SandboxPolicy) -> None          # raise to refuse
BaselinePolicyConfiguration(required_capabilities=(), allowed_network=None,
                            max_execution_timeout=None, max_memory_bytes=None,
                            require_read_only_root=False)
BaselinePolicyValidator(configuration: BaselinePolicyConfiguration, /)
PolicyLookupRequest(name: str)
async ConfigurationProvider.policy(request: PolicyLookupRequest, /) -> SandboxPolicy  # contract 3; KeyError if unknown
async ConfigurationProvider.names() -> tuple[str, ...]
TomlConfigurationProviderConfiguration(path, max_bytes: int = 1048576)
TomlConfigurationProvider(configuration: TomlConfigurationProviderConfiguration, /)
policy_from_mapping(data: Mapping[str, Any]) -> SandboxPolicy
ResolutionRequest(policy: SandboxPolicy, candidates: Sequence[Candidate])
async BackendResolver.resolve(request: ResolutionRequest, /) -> Backend    # contract 3
CapabilityResolverConfiguration(prefer: Sequence[Capability] = (),
                                max_evidence_age: float | None = None)
CapabilityResolver(configuration: CapabilityResolverConfiguration | None = None, /)
BackendSelectionRequest(policy: SandboxPolicy, backends: Sequence[Backend],
                        resolver: BackendResolver | None = None)
async select_backend(request: BackendSelectionRequest, /) -> Backend
PolicyRequirement(policy: SandboxPolicy, max_evidence_age: float | None = None,
                  now: float | None = None)
Candidate.unsatisfied(requirement: PolicyRequirement, /) -> tuple[str, ...]
CompatibilityRequest(requirement: PolicyRequirement, report: BackendReport)
policy_compatibility(request: CompatibilityRequest, /) -> tuple[str, ...]
EvidenceFreshness(max_age: float, now: float | None = None)
BackendReport.is_fresh(freshness: EvidenceFreshness, /) -> bool
QuotaConfiguration(max_instances=None, max_memory_bytes=None, max_cpu_cores=None,
                   max_processes=None)                # at least one
QuotaResourceController(configuration: QuotaConfiguration, /)
QuotaUsageRequest(tenant: str)
QuotaResourceController.usage(request: QuotaUsageRequest, /) -> tuple[int, int, float, int]
MappingConfigurationProviderConfiguration(policies: Mapping[str, SandboxPolicy])
MappingConfigurationProvider(configuration: MappingConfigurationProviderConfiguration, /)
ResourceClaimRequest(tenant: str, sandbox_id: str, policy: SandboxPolicy)
ResourceClaim.from_policy(request: ResourceClaimRequest, /) -> ResourceClaim
CommandRequest(argv: Sequence[str], stdin: bool = False)
async CommandRunner.spawn(request: CommandRequest, /) -> asyncio.subprocess.Process  # contract 3
PluginLoadRequest(reference: str, base: type[T], trusted: Collection[str])
load_trusted_plugin(request: PluginLoadRequest[T], /) -> type[T]

ArtifactListRequest(prefix: str = "")
ArtifactExistenceRequest(key: str)
ArtifactDeletionRequest(key: str)
async ArtifactStore.exists(request: ArtifactExistenceRequest, /) -> bool  # contract 4
async ArtifactStore.delete(request: ArtifactDeletionRequest, /) -> bool
async ArtifactStore.list(request: ArtifactListRequest, /) -> tuple[str, ...]
ArtifactSigningRequest(payload: bytes)
ArtifactSigner.sign(request: ArtifactSigningRequest, /) -> bytes  # contract 3
WorkspaceExportRequest(destination: Path)
WorkspaceImportRequest(source: Path)
RootImportRequest(source: Path)
RestoreEnvironmentRequest(recorded: Mapping[str, str] = {})
async BackendSession.export_workspace(request: WorkspaceExportRequest, /) -> None  # contract 5
async BackendSession.import_workspace(request: WorkspaceImportRequest, /) -> None
async BackendSession.import_root(request: RootImportRequest, /) -> None
async BackendSession.check_restore_environment(request: RestoreEnvironmentRequest, /) -> None
TerminationSignalRequest(force: bool = False)
async TerminationDriver.signal(request: TerminationSignalRequest, /) -> None  # contract 3
LoggingEventSinkConfiguration(logger: logging.Logger | None = None)
LoggingEventSink(configuration: LoggingEventSinkConfiguration | None = None, /)
FanOutEventSinkConfiguration(sinks: Sequence[EventSink])
FanOutEventSink(configuration: FanOutEventSinkConfiguration, /)
RecordingEventSinkConfiguration(capacity: int = 1000)
RecordingEventSink(configuration: RecordingEventSinkConfiguration | None = None, /)
RedactorConfiguration(replacement: bytes = b"[REDACTED]")
Redactor(configuration: RedactorConfiguration | None = None, /)  # contract 4
OutputRedactionRequest(chunks: AsyncIterable[OutputChunk])
Redactor.redact_output(request: OutputRedactionRequest, /) -> AsyncGenerator[OutputChunk]
ShutdownSignalsConfiguration(signals: Sequence[signal.Signals] | None = None)  # None: platform default
ShutdownSignals(configuration: ShutdownSignalsConfiguration | None = None, /)
shutdown_on_signals(configuration: ShutdownSignalsConfiguration | None = None, /)
```

`SandboxConfiguration` validates and freezes every field when constructed; `Sandbox` rejects any other argument type with `TypeError`. `Sandbox` defaults `event_sink` to `LoggingEventSink()`. `artifact_secrets` is excluded from `repr()`. `SandboxCreateRequest()`
selects the default `SandboxPolicy()` with no snapshots. `policy_validators` run in order in `create()` before any
backend work; they can only refuse a policy, never bypass backend enforcement.
Artifact operations fail with `SandboxCapabilityError` when no
`artifact_store` was given. When `require_signed_artifacts=True`, restore rejects
unsigned manifests and publication requires `artifact_signer`. Any manifest that
contains a signature always requires a matching explicitly trusted verifier.
Private-key storage and trusted-key distribution remain caller responsibilities.

## Built-in backends

```text
PodmanBackend(configuration: PodmanBackendConfiguration, /)
DockerBackend(configuration: DockerBackendConfiguration, /)
KubernetesBackend(configuration: KubernetesBackendConfiguration, /)
LinuxNamespaceBackend(configuration: LinuxNamespaceBackendConfiguration, /)
MacOSSeatbeltBackend(configuration: MacOSSeatbeltBackendConfiguration | None = None, /)
WindowsJobBackend(configuration: WindowsJobBackendConfiguration, /)
WindowsAppContainerBackend(configuration: WindowsAppContainerBackendConfiguration | None = None, /)
```

Each configuration is a frozen dataclass that validates its fields when it is
built, raising `TypeError` for a wrong type and `ValueError` for an invalid value,
and normalizes collections (read-only paths to tuples, the Kubernetes
`node_selector` to a read-only mapping). The backend rejects any other argument
type with `TypeError`. Host probing happens only in `discover()` and `prepare()`,
never at construction. The [backend reference](../api/backends.md) documents every field.

## Models

```text
SandboxPolicy(network=NetworkAccess.NONE,
              read_only_root=True, memory_bytes=None, cpu_cores=None,
              process_limit=None, instance_budget: ResourceBudget | None = None,
              scratch_bytes=None, scratch_inodes=None, workspace=False,
              workspace_bytes: int | None = None,
              required_capabilities: tuple[Capability, ...] = (),
              execution_timeout=30.0, max_concurrent_executions=4,
              output_queue_chunks=16, stdout_limit=1048576, stderr_limit=1048576,
              termination=TerminationPolicy(),
              mounts: tuple[BindMount, ...] = (), egress_proxy: str | None = None)
BindMount(source: str, target: str, read_only=True, executable=False)
TerminationPolicy(attempts=3, graceful_timeout=5.0, force_timeout=2.0,
                  verification_interval=0.5, retry_delay=1.0,
                  total_timeout=60.0, cleanup_deadline=90.0)
ResourceBudget(memory_bytes=None, cpu_cores=None, process_limit=None)
SandboxCreateRequest(*, policy=None, workspace_snapshot=None, container_snapshot=None)
CheckpointRequest(key, leave_running=True)
CheckpointRestoreRequest(key, timeout=None, keep_connections=False)
SnapshotRequest(key)
ContainerSnapshotRequest(key)
CancellationRequest(force=False)
ArtifactListRequest(prefix="")    # artifact-key alphabet only
ArtifactDeletionRequest(key)
ExecutionRequest(argv: tuple[str, ...], stdin: bytes | None = None,
                 environment: Mapping[str, str] = {}, cwd="/", timeout: float | None = None)
ShellExecutionRequest(script, *, args=(), interpreter="/bin/sh", stdin=None,
                      environment={}, cwd="/", timeout=None)
PythonExecutionRequest(source, *, args=(), interpreter="python3", stdin=None,
                        environment={}, cwd="/", timeout=None)
ExecutionRequest.shell(request: ShellExecutionRequest) -> ExecutionRequest
ExecutionRequest.python(request: PythonExecutionRequest) -> ExecutionRequest
EnvironmentInheritanceRequest(names: tuple[str, ...], source: Mapping[str, str], required=True)
inherit_environment(request: EnvironmentInheritanceRequest) -> dict[str, str]
ExecutionResult(sandbox_id, execution_id, exit_code, stdout, stderr,
                stdout_truncated, stderr_truncated, duration, termination)
OutputChunk(stream: "stdout" | "stderr", data: bytes)
TerminationReport(boundary_id, attempts, observations,
                  state: "terminated" | "non_empty" | "unknown",
                  resources_released, notes=())
BackendReport(name, available, capabilities: Mapping[Capability, CapabilityEvidence],
              limitations=(), error=None)
CapabilityEvidence(state: CapabilityState, detail: str)
ArtifactManifest(kind: ArtifactKind, backend, format, archive, sha256, size, created_at)
ArtifactSignature(algorithm, key_id, value)
```

## Execution semantics

- `ExecutionRequest.argv` is an argv vector; no host shell interprets it. The
  environment starts empty: only the given variables are passed, with portable names
  and at most 64 KiB in total. `cwd` is an absolute path inside the boundary.
- `ExecutionRequest.shell()` builds `(interpreter, "-c", script, "isolattice-script",
  *args)`, so extra arguments reach the script as `$1`, `$2`, ... and are never
  re-parsed. `ExecutionRequest.python()` builds `(interpreter, "-I", "-c", source,
  *args)`; `-I` ignores `PYTHON*` variables and the user site directory. Both request
  models copy arguments and environment variables and share `ExecutionRequest`'s
  validation rules. Wrong types raise `TypeError`; invalid values raise `ValueError`.
- Host inheritance is opt-in and explicit: `inherit_environment()` copies only the
  named variables from a caller-supplied mapping (usually `os.environ`), rejects
  wildcards and repeated names, and raises when a required variable is missing.
- `run()` drains both streams into captures bounded by `stdout_limit` and
  `stderr_limit` and sets the truncation flags. `start()` returns a handle whose
  `output()` yields chunks with backpressure from a queue of `output_queue_chunks`;
  consume it while awaiting `wait()`.
- A nonzero exit code is a result, not an error. A deadline raises
  `SandboxTimeoutError` carrying the cleanup report.
- An instance admits up to `max_concurrent_executions` concurrent executions, each in
  its own boundary. Cancelling one execution terminates only its boundary.
- `stop()` terminates gracefully, `kill()` skips the grace period but not
  verification, and `close()` equals `stop()`. Concurrent calls share one owned stop
  task; repeated calls return its outcome.
- `snapshot()` requires `workspace=True` and no active execution.
  `checkpoint()` and `snapshot_container()` require a running execution that is not
  paused.
- `pause()` freezes a running execution's whole boundary and `resume()` thaws it;
  both need a backend reporting `PAUSE`, otherwise `SandboxCapabilityError`. The
  execution deadline keeps running while paused, and cancelling, stopping or timing
  out a paused execution resumes it before verified termination.

## Example

```python
import asyncio

from isolattice import (
    ExecutionRequest,
    PodmanBackend,
    PodmanBackendConfiguration,
    Sandbox,
    SandboxConfiguration,
    SandboxCreateRequest,
    SandboxPolicy,
)


async def main() -> None:
    backend = PodmanBackend(
        PodmanBackendConfiguration(
            connection="isolattice-rootless", image="docker.io/library/alpine:3.22"
        )
    )
    policy = SandboxPolicy()
    async with Sandbox(SandboxConfiguration(backend=backend)) as sandbox:
        async with await sandbox.create(SandboxCreateRequest(policy=policy)) as instance:
            result = await instance.run(ExecutionRequest(argv=("echo", "hello")))
            print(result.exit_code, result.stdout, result.termination.state)


asyncio.run(main())
```

## Extension points

All extension points are abstract base classes, passed explicitly to their owner. Their
contracts are in [backend contracts](07-backend-contracts.md), the
[termination engine](11-termination-engine.md), [snapshots](13-snapshot-architecture.md)
and [observability](18-observability.md). Errors are specified in the
[exception model](12-exception-model.md).
