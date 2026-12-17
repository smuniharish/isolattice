# Policies and models

Policies, requests and results are frozen dataclasses validated on
construction. Building them performs no I/O.

## Policies

::: isolattice.SandboxPolicy

::: isolattice.SandboxCreateRequest

::: isolattice.TerminationPolicy

::: isolattice.ResourceBudget

::: isolattice.NetworkAccess

::: isolattice.EgressRule

::: isolattice.TransportProtocol

::: isolattice.BindMount

## Execution

::: isolattice.ExecutionRequest

::: isolattice.ShellExecutionRequest

::: isolattice.PythonExecutionRequest

::: isolattice.EnvironmentInheritanceRequest

::: isolattice.inherit_environment

::: isolattice.ExecutionResult

::: isolattice.ExecutionBatchRequest

::: isolattice.OutputChunk

::: isolattice.TerminationReport

## Capabilities

::: isolattice.Capability

::: isolattice.CapabilityState

::: isolattice.CapabilityEvidence

::: isolattice.BackendReport

::: isolattice.DISABLEABLE_CAPABILITIES

## Health and usage

::: isolattice.SandboxHealth

::: isolattice.ResourceUsage

## Artifacts

::: isolattice.CheckpointRequest

::: isolattice.CheckpointRestoreRequest

::: isolattice.ArtifactKind

::: isolattice.ArtifactManifest

::: isolattice.ArtifactSignature

::: isolattice.ArtifactListRequest

::: isolattice.ArtifactExistenceRequest

::: isolattice.ArtifactDeletionRequest

::: isolattice.validate_artifact_key
