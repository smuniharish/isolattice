"""Validation, immutability and normalization of the 0.4 single-object request models."""

from __future__ import annotations

import asyncio
import dataclasses
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from isolattice import (
    ArtifactDeletionRequest,
    ArtifactExistenceRequest,
    ArtifactListRequest,
    ArtifactSigningRequest,
    CancellationRequest,
    ContainerSnapshotRequest,
    ExecutionBatchRequest,
    ExecutionRequest,
    LocalArtifactStore,
    LocalArtifactStoreConfiguration,
    MappingConfigurationProvider,
    MappingConfigurationProviderConfiguration,
    OutputChunk,
    OutputRedactionRequest,
    PolicyLookupRequest,
    QuotaUsageRequest,
    RedactorConfiguration,
    RestoreEnvironmentRequest,
    RootImportRequest,
    SandboxPolicy,
    SnapshotRequest,
    TerminationSignalRequest,
    WorkspaceExportRequest,
    WorkspaceImportRequest,
)
from isolattice.remote import (
    AuthenticationRequest,
    EndpointStatus,
    PlacementRequest,
    PriorityPlacement,
    PriorityPlacementConfiguration,
    RemoteEndpoint,
    RoundRobinPlacement,
    TokenAuthenticator,
    TokenAuthenticatorConfiguration,
    UnreconciledSessionsRequest,
    unreconciled_sessions,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable

_ANY: Any = None


async def _chunks() -> AsyncIterator[OutputChunk]:
    yield OutputChunk("stdout", b"x")


def _valid() -> list[object]:
    return [
        SnapshotRequest("runs/base"),
        ContainerSnapshotRequest("roots/base"),
        CancellationRequest(),
        PolicyLookupRequest("default"),
        ArtifactListRequest(),
        ArtifactDeletionRequest("runs/base"),
        ArtifactExistenceRequest("runs/base"),
        ArtifactSigningRequest(b"manifest"),
        WorkspaceExportRequest(Path("out.tar")),
        WorkspaceImportRequest(Path("in.tar")),
        RootImportRequest(Path("root.tar")),
        RestoreEnvironmentRequest({"engine": "podman"}),
        TerminationSignalRequest(),
        RedactorConfiguration(),
        OutputRedactionRequest(_chunks()),
        QuotaUsageRequest("tenant-a"),
        ExecutionBatchRequest(()),
        AuthenticationRequest("token"),
        UnreconciledSessionsRequest("journal.sqlite3"),
        PlacementRequest(()),
        PriorityPlacementConfiguration({"https://a.example": 1}),
    ]


@pytest.mark.parametrize("request_model", _valid(), ids=lambda model: type(model).__name__)
def test_request_models_are_frozen(request_model: object) -> None:
    field = dataclasses.fields(request_model)[0].name  # pyrefly: ignore[bad-argument-type]
    with pytest.raises(dataclasses.FrozenInstanceError):
        setattr(request_model, field, _ANY)


def test_request_model_defaults() -> None:
    assert CancellationRequest().force is False
    assert TerminationSignalRequest().force is False
    assert ArtifactListRequest().prefix == ""
    assert RedactorConfiguration().replacement == b"[REDACTED]"
    assert ExecutionBatchRequest(()).requests == ()


@pytest.mark.parametrize(
    ("model", "value", "error"),
    [
        (SnapshotRequest, 3, TypeError),
        (SnapshotRequest, "", ValueError),
        (SnapshotRequest, "../escape", ValueError),
        (SnapshotRequest, "/absolute", ValueError),
        (ContainerSnapshotRequest, None, TypeError),
        (ContainerSnapshotRequest, "a/../b", ValueError),
        (CancellationRequest, "yes", TypeError),
        (CancellationRequest, 1, TypeError),
        (PolicyLookupRequest, 3, TypeError),
        (PolicyLookupRequest, "", ValueError),
        (ArtifactListRequest, 3, TypeError),
        (ArtifactListRequest, "a" * 513, ValueError),
        (ArtifactListRequest, "runs/*", ValueError),
        (ArtifactDeletionRequest, b"key", TypeError),
        (ArtifactDeletionRequest, "a//b", ValueError),
        (ArtifactExistenceRequest, "", ValueError),
        (ArtifactSigningRequest, "text", TypeError),
        (WorkspaceExportRequest, "out.tar", TypeError),
        (WorkspaceImportRequest, 3, TypeError),
        (RootImportRequest, None, TypeError),
        (RestoreEnvironmentRequest, [], TypeError),
        (RestoreEnvironmentRequest, {"engine": 1}, TypeError),
        (TerminationSignalRequest, "force", TypeError),
        (RedactorConfiguration, "text", TypeError),
        (OutputRedactionRequest, [], TypeError),
        (QuotaUsageRequest, 3, TypeError),
        (QuotaUsageRequest, "", ValueError),
        (QuotaUsageRequest, "bad tenant", ValueError),
        (ExecutionBatchRequest, "abc", TypeError),
        (ExecutionBatchRequest, [1], TypeError),
        (AuthenticationRequest, 3, TypeError),
        (AuthenticationRequest, "", ValueError),
        (UnreconciledSessionsRequest, 3, TypeError),
        (UnreconciledSessionsRequest, "", ValueError),
        (PlacementRequest, 3, TypeError),
        (PlacementRequest, [1], TypeError),
        (PriorityPlacementConfiguration, [], TypeError),
        (PriorityPlacementConfiguration, {"https://a.example": True}, TypeError),
        (TokenAuthenticatorConfiguration, {}, ValueError),
        (TokenAuthenticatorConfiguration, [], TypeError),
    ],
)
def test_request_models_reject_invalid_input(
    model: Callable[[object], object], value: object, error: type[Exception]
) -> None:
    with pytest.raises(error):
        model(value)


def test_request_models_copy_mutable_inputs() -> None:
    recorded = {"engine": "podman"}
    environment = RestoreEnvironmentRequest(recorded)
    recorded["engine"] = "docker"
    assert environment.recorded == {"engine": "podman"}
    with pytest.raises(TypeError):
        environment.recorded["engine"] = "docker"  # pyrefly: ignore[unsupported-operation]

    run = ExecutionRequest(argv=("/bin/true",))
    batch = ExecutionBatchRequest(request for request in [run, run])
    assert batch.requests == (run, run)

    endpoint = EndpointStatus(RemoteEndpoint("https://a.example", "s" * 32), True, 0, 4, 0.01)
    candidates = [endpoint]
    placement = PlacementRequest(candidates)
    candidates.clear()
    assert placement.candidates == (endpoint,)

    priorities = {"https://a.example/": 2}
    configuration = PriorityPlacementConfiguration(priorities)
    priorities["https://b.example"] = 1
    assert dict(configuration.priorities) == {"https://a.example": 2}


def test_secret_request_fields_are_excluded_from_repr() -> None:
    token = "s" * 40
    assert token not in repr(AuthenticationRequest(token))
    assert token not in repr(TokenAuthenticatorConfiguration({token: "alice"}))


def test_operations_reject_requests_of_the_wrong_type(tmp_path: Path) -> None:
    store = LocalArtifactStore(LocalArtifactStoreConfiguration(tmp_path))
    provider = MappingConfigurationProvider(
        MappingConfigurationProviderConfiguration({"default": SandboxPolicy()})
    )
    authenticator = TokenAuthenticator(TokenAuthenticatorConfiguration({"t" * 32: "alice"}))

    async def check() -> None:
        with pytest.raises(TypeError, match="ArtifactExistenceRequest"):
            await store.exists("key")  # pyrefly: ignore[bad-argument-type]
        with pytest.raises(TypeError, match="ArtifactDeletionRequest"):
            await store.delete(ArtifactExistenceRequest("key"))  # pyrefly: ignore[bad-argument-type]
        with pytest.raises(TypeError, match="ArtifactListRequest"):
            await store.list("")  # pyrefly: ignore[bad-argument-type]
        with pytest.raises(TypeError, match="PolicyLookupRequest"):
            await provider.policy("default")  # pyrefly: ignore[bad-argument-type]
        with pytest.raises(TypeError, match="AuthenticationRequest"):
            await authenticator.authenticate("t" * 32)  # pyrefly: ignore[bad-argument-type]
        with pytest.raises(TypeError, match="UnreconciledSessionsRequest"):
            await unreconciled_sessions(tmp_path / "journal")  # pyrefly: ignore[bad-argument-type]
        assert await authenticator.authenticate(AuthenticationRequest("t" * 32)) == "alice"
        assert await provider.policy(PolicyLookupRequest("default")) == SandboxPolicy()

    asyncio.run(check())
    for strategy in (
        RoundRobinPlacement(),
        PriorityPlacement(PriorityPlacementConfiguration({"https://a.example": 1})),
    ):
        with pytest.raises(TypeError, match="PlacementRequest"):
            strategy.order(())  # pyrefly: ignore[bad-argument-type]
