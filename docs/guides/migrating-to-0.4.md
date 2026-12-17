# Migrating to 0.4

Isolattice 0.4.0 completes the single-object public API. Every exported
operation now takes at most one documented, validated and immutable request or
configuration model. Scalar, keyword, variadic and multi-argument forms are
removed, and no compatibility wrappers remain. Passing any other type raises
`TypeError`, and invalid field values raise `ValueError` when the model is built.

The change is source-incompatible. Behaviour, error semantics, cancellation and
cleanup guarantees are otherwise unchanged.

```mermaid
flowchart LR
    A["Caller"] -->|"builds"| B["Frozen request model"]
    B -->|"validates types and values"| C{"Valid?"}
    C -->|"no"| D["TypeError / ValueError<br/>before any side effect"]
    C -->|"yes"| E["Operation(request, /)"]
    E --> F["Unchanged runtime behaviour"]
```

## Sandbox, execution and artifacts

| 0.3 | 0.4 |
| --- | --- |
| `instance.snapshot("key")` | `instance.snapshot(SnapshotRequest("key"))` |
| `handle.snapshot_container("key")` | `handle.snapshot_container(ContainerSnapshotRequest("key"))` |
| `handle.cancel()` / `handle.cancel(force=True)` | `handle.cancel(CancellationRequest())` / `handle.cancel(CancellationRequest(force=True))` |
| `sandbox.list_artifacts("runs/")` | `sandbox.list_artifacts(ArtifactListRequest("runs/"))` |
| `sandbox.delete_artifact("key")` | `sandbox.delete_artifact(ArtifactDeletionRequest("key"))` |
| `pool.map(requests)` | `pool.map(ExecutionBatchRequest(requests))` |
| `provider.policy("name")` | `provider.policy(PolicyLookupRequest("name"))` |
| `controller.usage("tenant")` | `controller.usage(QuotaUsageRequest("tenant"))` |

```python
from isolattice import (
    ArtifactDeletionRequest,
    ArtifactListRequest,
    CancellationRequest,
    SnapshotRequest,
)

manifest = await instance.snapshot(SnapshotRequest("runs/build-42"))
keys = await sandbox.list_artifacts(ArtifactListRequest("runs/"))
removed = await sandbox.delete_artifact(ArtifactDeletionRequest("runs/build-42"))
report = await handle.cancel(CancellationRequest(force=True))
```

`ArtifactListRequest` defaults to an empty prefix, which lists every key, and
`CancellationRequest` defaults to a graceful cancellation.

## Constructors

| 0.3 | 0.4 |
| --- | --- |
| `MappingConfigurationProvider(policies)` | `MappingConfigurationProvider(MappingConfigurationProviderConfiguration(policies))` |
| `LoggingEventSink(logger)` | `LoggingEventSink(LoggingEventSinkConfiguration(logger))` or `LoggingEventSink()` |
| `FanOutEventSink(sinks)` | `FanOutEventSink(FanOutEventSinkConfiguration(sinks))` |
| `RecordingEventSink(capacity=100)` | `RecordingEventSink(RecordingEventSinkConfiguration(capacity=100))` or `RecordingEventSink()` |
| `shutdown_on_signals(signals)` / `ShutdownSignals(signals)` | `shutdown_on_signals(ShutdownSignalsConfiguration(signals))` |
| `TokenAuthenticator(tokens)` | `TokenAuthenticator(TokenAuthenticatorConfiguration(tokens))` |
| `PriorityPlacement(priorities)` | `PriorityPlacement(PriorityPlacementConfiguration(priorities))` |
| `Redactor(replacement=b"...")` subclasses | `RedactorConfiguration(b"...")` passed to the subclass constructor |

Configurations copy mutable inputs into read-only tuples or mappings, and
`TokenAuthenticatorConfiguration` excludes tokens from `repr()`.

## Functions

| 0.3 | 0.4 |
| --- | --- |
| `redactor.redact_output(chunks)` | `redactor.redact_output(OutputRedactionRequest(chunks))` |
| `unreconciled_sessions(path)` | `unreconciled_sessions(UnreconciledSessionsRequest(path))` |
| `check_configuration_provider(provider)` | `check_configuration_provider(ConfigurationProviderCheck(provider))` |

## Extension contracts

Each extension point below advanced its `contract_version`. An implementation
pinned to the previous version is rejected with `TypeError` when its class is
defined. Update the method signatures, check the request type, and then update the
pin.

| Extension point | Version | Changed methods |
| --- | --- | --- |
| `BackendSession` | 5 | `export_workspace(WorkspaceExportRequest)`, `import_workspace(WorkspaceImportRequest)`, `import_root(RootImportRequest)`, `check_restore_environment(RestoreEnvironmentRequest)` |
| `ArtifactStore` | 4 | `exists(ArtifactExistenceRequest)`, `delete(ArtifactDeletionRequest)`, `list(ArtifactListRequest)` |
| `Redactor` | 4 | constructor takes `RedactorConfiguration`; `redact_output(OutputRedactionRequest)` |
| `ArtifactSigner` | 3 | `sign(ArtifactSigningRequest)` |
| `ConfigurationProvider` | 3 | `policy(PolicyLookupRequest)` |
| `TerminationDriver` | 3 | `signal(TerminationSignalRequest)` |
| `Authenticator` | 3 | `authenticate(AuthenticationRequest)` |
| `PlacementStrategy` | 3 | `order(PlacementRequest)` |

A migrated implementation looks like this:

```python
from typing import ClassVar

from isolattice import ArtifactDeletionRequest, ArtifactExistenceRequest, ArtifactStore


class MyStore(ArtifactStore):
    contract_version: ClassVar[int] = 4

    async def exists(self, request: ArtifactExistenceRequest, /) -> bool:
        if not isinstance(request, ArtifactExistenceRequest):
            raise TypeError("request must be an ArtifactExistenceRequest")
        return await self._exists(request.key)

    async def delete(self, request: ArtifactDeletionRequest, /) -> bool:
        if not isinstance(request, ArtifactDeletionRequest):
            raise TypeError("request must be an ArtifactDeletionRequest")
        return await self._delete(request.key)
```

The conformance checks in `isolattice.testing` require an implementation to raise
`TypeError` for an argument of the wrong type. Do not accept bare strings for
compatibility.

## Checking a migration

1. Run your type checker; every removed form is a type error.
2. Run your tests; a remaining scalar call raises `TypeError` at run time.
3. Run the `isolattice.testing` conformance checks against each custom extension.
