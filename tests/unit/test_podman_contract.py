from __future__ import annotations

import asyncio
import json
import os
import sys
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from isolattice import (
    Capability,
    CapabilityState,
    ExecutionRequest,
    PodmanBackend,
    PodmanBackendConfiguration,
    SandboxArtifactError,
    SandboxBackendError,
    SandboxCapabilityError,
    SandboxError,
    SandboxExecutionError,
    SandboxPolicy,
    TerminationReport,
    TerminationSignalRequest,
    TerminationVerificationError,
)
from isolattice.backend import (
    Boundary,
    BoundaryCheckpointRequest,
    BoundaryCreationRequest,
    BoundaryRestoreRequest,
    BoundaryStartRequest,
    BoundaryTerminationRequest,
    ExitCodeRequest,
    PreparationRequest,
    RecoverableReconciliationRequest,
    RecoveryBoundary,
    RecoveryContext,
    RecoveryResource,
    RecoveryState,
)
from isolattice.backends import _cli, podman
from isolattice.termination import BoundaryState, Observation


def engine() -> podman._Engine:
    return podman._Engine(
        "podman", "explicit-test-connection", 1, "b" * 64, frozenset({"CAP_KILL"})
    )


def boundary() -> Boundary:
    return Boundary("a" * 64, "owned", "sandbox", "execution")


def exception_tree(error: BaseException) -> list[BaseException]:
    result = [error]
    if isinstance(error, BaseExceptionGroup):
        for child in error.exceptions:
            result.extend(exception_tree(child))
    if error.__cause__ is not None:
        result.extend(exception_tree(error.__cause__))
    return result


def test_instance_cleanup_retries_after_a_transient_engine_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def check() -> None:
        session = podman._PodmanSession(engine(), sandbox_id="a" * 32)
        session._pod_name = "owned-pod"
        attempts = 0

        async def owned(kind: str, name: str) -> dict[str, object] | None:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise SandboxBackendError("engine unavailable")
            return None

        monkeypatch.setattr(session, "_owned", owned)
        with pytest.raises(SandboxBackendError, match="engine unavailable"):
            await session.close()
        await session.close()
        await session.close()
        assert attempts == 2

    asyncio.run(check())


def test_pod_cleanup_never_removes_a_replacement_by_reused_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sandbox_id = "b" * 32
    name = f"isolattice-{sandbox_id}"
    original, replacement = "a" * 64, "c" * 64
    current: str | None = original
    removals: list[str] = []

    async def owned(kind: str, inspected: str) -> dict[str, object] | None:
        nonlocal current
        assert (kind, inspected) == ("pod", name)
        if current is None:
            return None
        identity = current
        current = replacement
        return {"Id": identity, "CreateInfra": False}

    async def invoke(
        _: podman._Engine, operation: str, *args: str, **kwargs: object
    ) -> _cli.CommandResult:
        nonlocal current
        if operation == "pod existence check":
            assert args[-1] == original
            return _cli.CommandResult(b"", b"", 1)
        assert operation == "pod removal"
        removals.append(args[-1])
        if args[-1] == name:
            current = None
            return _cli.CommandResult(b"", b"", 0)
        assert args[-1] == original
        raise SandboxBackendError("the original pod disappeared")

    async def check() -> None:
        session = podman._PodmanSession(engine(), sandbox_id=sandbox_id)
        session._pod_name = name
        session._pod_ids[name] = original
        monkeypatch.setattr(session, "_owned", owned)
        monkeypatch.setattr(podman, "_invoke", invoke)
        with pytest.raises(SandboxBackendError, match="original pod"):
            await session.close()
        assert current == replacement
        assert not session._closed
        with pytest.raises(TerminationVerificationError, match="pod identity changed"):
            await session.close()
        assert current == replacement
        assert not session._closed
        assert removals == [original]

    asyncio.run(check())


@pytest.mark.parametrize("failure", ["error", "unknown", "wrong-identity", "unreleased"])
def test_reconcile_retains_instance_resources_until_container_release_is_verified(
    monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    attempts = 0
    closes = 0
    sandbox_id = "b" * 32
    execution_id = "c" * 32
    identifier = "a" * 64

    async def probe(self: PodmanBackend) -> podman._Engine:
        return engine()

    async def invoke(
        _: podman._Engine, operation: str, *args: str, **kwargs: object
    ) -> _cli.CommandResult:
        if operation in ("pod existence check", "volume existence check"):
            return _cli.CommandResult(b"", b"", 1)
        if operation in (
            "owned image listing",
            "owned pod recovery listing",
            "owned volume recovery listing",
        ):
            return _cli.CommandResult(b"", b"", 0)
        if operation == "owned container recovery listing":
            return _cli.CommandResult(identifier.encode(), b"", 0)
        assert operation == "container inspection"
        return _cli.CommandResult(
            json.dumps(
                {
                    "Id": identifier,
                    "Name": f"isolattice-{sandbox_id}-{execution_id}",
                    "Config": {
                        "Labels": {
                            podman._OWNER_LABEL: sandbox_id,
                            podman._EXECUTION_LABEL: execution_id,
                        }
                    },
                }
            ).encode(),
            b"",
            0,
        )

    async def terminate(self: object, request: BoundaryTerminationRequest, /) -> TerminationReport:
        boundary = request.boundary
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            if failure == "unknown":
                return TerminationReport(boundary.boundary_id, 1, 1, "unknown", False)
            if failure == "wrong-identity":
                return TerminationReport("different-boundary", 1, 2, "terminated", True)
            if failure == "unreleased":
                return TerminationReport(boundary.boundary_id, 1, 2, "terminated", False)
            raise TerminationVerificationError("injected unknown container state")
        return TerminationReport(boundary.boundary_id, 1, 2, "terminated", True)

    async def close(self: object) -> None:
        nonlocal closes
        closes += 1

    monkeypatch.setattr(PodmanBackend, "_probe", probe)
    monkeypatch.setattr(podman, "_invoke", invoke)
    monkeypatch.setattr(podman._PodmanSession, "terminate", terminate)
    monkeypatch.setattr(podman._PodmanSession, "close", close)
    target = PodmanBackend(PodmanBackendConfiguration(connection="test", image="image"))
    evidence = RecoveryState(
        f"{type(target).__module__}:{type(target).__qualname__}",
        "ab" * 32,
        True,
        (RecoveryResource("podman-connection", target._connection_fingerprint()),),
        (
            RecoveryBoundary(
                execution_id, "container", f"isolattice-{sandbox_id}-{execution_id}", identifier
            ),
        ),
    )
    with pytest.raises(TerminationVerificationError):
        asyncio.run(
            target.reconcile_recoverable(
                RecoverableReconciliationRequest(sandbox_id, SandboxPolicy().termination, evidence)
            )
        )
    assert closes == 0
    reports = asyncio.run(
        target.reconcile_recoverable(
            RecoverableReconciliationRequest(sandbox_id, SandboxPolicy().termination, evidence)
        )
    )
    assert len(reports) == 1
    assert reports[0].resources_released
    assert attempts == 2
    assert closes == 1


@pytest.mark.parametrize(
    "problem",
    [
        "none",
        "missing",
        "pending",
        "replacement",
        "wrong-owner",
        "missing-owner",
        "gone",
        "volume",
        "renamed-volume",
        "wrong-volume-type",
        "pod-replaced",
        "unrecorded-pod",
        "image-intent",
        "inspection-failure",
    ],
)
def test_durable_podman_recovery_rejects_ambiguous_identity(
    monkeypatch: pytest.MonkeyPatch, problem: str
) -> None:
    sandbox_id, execution_id = "b" * 32, "c" * 32
    identifier, replacement, pod_id = "a" * 64, "d" * 64, "e" * 64
    name = f"isolattice-{sandbox_id}-{execution_id}"
    pod_name = f"isolattice-{sandbox_id}"
    volume = f"isolattice-{sandbox_id}-workspace"
    target = PodmanBackend(PodmanBackendConfiguration(connection="test", image="image"))
    resources = [RecoveryResource("podman-connection", target._connection_fingerprint())]
    if problem == "pod-replaced":
        resources.append(RecoveryResource("pod", pod_name, pod_id))
    if problem == "image-intent":
        resources.append(RecoveryResource("image-intent", "snapshot"))
    evidence: RecoveryState | None = RecoveryState(
        f"{type(target).__module__}:{type(target).__qualname__}",
        "ab" * 32,
        True,
        tuple(resources),
        (
            RecoveryBoundary(execution_id)
            if problem == "pending"
            else RecoveryBoundary(execution_id, "container", name, identifier),
        ),
    )
    if problem == "missing":
        evidence = None
    terminated: list[str] = []
    operations: list[str] = []

    async def probe(self: PodmanBackend) -> podman._Engine:
        return engine()

    async def invoke(
        _: podman._Engine, operation: str, *args: str, **kwargs: object
    ) -> _cli.CommandResult:
        operations.append(operation)
        if operation == "pod existence check":
            exists = problem == "pod-replaced" and args[-1] == pod_name
            return _cli.CommandResult(b"", b"", 0 if exists else 1)
        if operation == "pod inspection":
            return _cli.CommandResult(
                json.dumps(
                    {
                        "Name": pod_name,
                        "Id": replacement,
                        "Labels": {podman._OWNER_LABEL: sandbox_id},
                    }
                ).encode(),
                b"",
                0,
            )
        if operation == "volume existence check":
            return _cli.CommandResult(
                b"", b"", 0 if problem in ("volume", "wrong-volume-type") else 1
            )
        if operation == "volume inspection":
            return _cli.CommandResult(
                json.dumps(
                    {
                        "Name": volume,
                        "Driver": "different" if problem == "wrong-volume-type" else "local",
                        "Labels": {podman._OWNER_LABEL: sandbox_id},
                    }
                ).encode(),
                b"",
                0,
            )
        if operation == "owned pod recovery listing":
            found = replacement.encode() if problem == "unrecorded-pod" else b""
            return _cli.CommandResult(found, b"", 0)
        if operation == "owned volume recovery listing":
            found = b"renamed-volume" if problem == "renamed-volume" else b""
            return _cli.CommandResult(found, b"", 0)
        if operation == "owned image listing":
            return _cli.CommandResult(b"", b"", 0)
        if operation == "owned container recovery listing":
            found = (
                b""
                if problem == "gone"
                else (replacement.encode() if problem == "replacement" else identifier.encode())
            )
            return _cli.CommandResult(found, b"", 0)
        assert operation == "container inspection"
        if problem == "inspection-failure":
            raise SandboxBackendError("injected inspection failure")
        labels = {
            podman._OWNER_LABEL: "other" if problem == "wrong-owner" else sandbox_id,
            podman._EXECUTION_LABEL: execution_id,
        }
        if problem == "missing-owner":
            del labels[podman._OWNER_LABEL]
        return _cli.CommandResult(
            json.dumps({"Id": identifier, "Name": name, "Config": {"Labels": labels}}).encode(),
            b"",
            0,
        )

    async def terminate(self: object, request: BoundaryTerminationRequest, /) -> TerminationReport:
        boundary = request.boundary
        terminated.append(boundary.boundary_id)
        return TerminationReport(boundary.boundary_id, 1, 2, "terminated", True)

    monkeypatch.setattr(PodmanBackend, "_probe", probe)
    monkeypatch.setattr(podman, "_invoke", invoke)
    monkeypatch.setattr(podman._PodmanSession, "terminate", terminate)
    if problem == "none":
        reports = asyncio.run(
            target.reconcile_recoverable(
                RecoverableReconciliationRequest(sandbox_id, SandboxPolicy().termination, evidence)
            )
        )
        assert len(reports) == 1
        assert terminated == [identifier]
    else:
        with pytest.raises((SandboxBackendError, TerminationVerificationError)):
            asyncio.run(
                target.reconcile_recoverable(
                    RecoverableReconciliationRequest(
                        sandbox_id, SandboxPolicy().termination, evidence
                    )
                )
            )
        assert terminated == []
        assert not any("removal" in operation for operation in operations)


@pytest.mark.parametrize(
    "problem",
    [
        "no-allocation",
        "pod-confirmed",
        "probe-confirmed",
        "pod-intent",
        "probe-intent",
        "pod-replaced",
        "probe-replaced",
        "boundary",
    ],
)
def test_unprepared_podman_recovery_reconciles_only_confirmed_evidence(
    monkeypatch: pytest.MonkeyPatch, problem: str
) -> None:
    sandbox_id, execution_id = "b" * 32, "c" * 32
    pod_id, probe_id, replacement = "e" * 64, "f" * 64, "d" * 64
    pod_name = f"isolattice-{sandbox_id}"
    probe_name = f"isolattice-{sandbox_id}-criu-probe"
    target = PodmanBackend(PodmanBackendConfiguration(connection="test", image="image"))
    resources = [RecoveryResource("podman-connection", target._connection_fingerprint())]
    if problem.startswith("pod"):
        resources.append(RecoveryResource("pod-intent", pod_name))
    if problem.startswith("probe"):
        resources.append(RecoveryResource("checkpoint-probe-intent", probe_name))
    if problem in ("pod-confirmed", "pod-replaced"):
        resources.append(RecoveryResource("pod", pod_name, pod_id))
    if problem in ("probe-confirmed", "probe-replaced"):
        resources.append(RecoveryResource("checkpoint-probe", probe_name, probe_id))
    evidence = RecoveryState(
        f"{type(target).__module__}:{type(target).__qualname__}",
        "ab" * 32,
        False,
        tuple(resources),
        (
            (
                RecoveryBoundary(
                    execution_id,
                    "container",
                    f"isolattice-{sandbox_id}-{execution_id}",
                    replacement,
                ),
            )
            if problem == "boundary"
            else ()
        ),
    )
    operations: list[str] = []
    closes = 0

    async def probe(self: PodmanBackend) -> podman._Engine:
        operations.append("probe")
        return engine()

    async def invoke(
        _: podman._Engine, operation: str, *args: str, **kwargs: object
    ) -> _cli.CommandResult:
        operations.append(operation)
        if operation == "pod existence check":
            exists = problem in ("pod-confirmed", "pod-replaced") and args[-1] == pod_name
            return _cli.CommandResult(b"", b"", 0 if exists else 1)
        if operation == "pod inspection":
            observed = replacement if problem == "pod-replaced" else pod_id
            return _cli.CommandResult(
                json.dumps(
                    {"Name": pod_name, "Id": observed, "Labels": {podman._OWNER_LABEL: sandbox_id}}
                ).encode(),
                b"",
                0,
            )
        if operation == "checkpoint probe existence":
            return _cli.CommandResult(
                b"", b"", 1 if "checkpoint probe removal" in operations else 0
            )
        if operation == "checkpoint probe inspection":
            observed = replacement if problem == "probe-replaced" else probe_id
            labels = {podman._OWNER_LABEL: sandbox_id, podman._EXECUTION_LABEL: "criu-probe"}
            return _cli.CommandResult(
                json.dumps(
                    {"Id": observed, "Name": probe_name, "Config": {"Labels": labels}}
                ).encode(),
                b"",
                0,
            )
        if operation == "checkpoint probe removal":
            assert args[-1] == probe_id
            return _cli.CommandResult(b"", b"", 0)
        if operation == "owned container recovery listing":
            found = probe_id.encode() if problem == "probe-confirmed" else b""
            return _cli.CommandResult(found, b"", 0)
        assert operation in (
            "volume existence check",
            "owned pod recovery listing",
            "owned volume recovery listing",
            "owned image listing",
        ), operation
        if operation == "owned pod recovery listing" and problem == "pod-confirmed":
            return _cli.CommandResult(pod_id.encode(), b"", 0)
        return _cli.CommandResult(b"", b"", 1 if operation.endswith("check") else 0)

    async def close(self: object) -> None:
        nonlocal closes
        closes += 1

    monkeypatch.setattr(PodmanBackend, "_probe", probe)
    monkeypatch.setattr(podman, "_invoke", invoke)
    monkeypatch.setattr(podman._PodmanSession, "close", close)
    reconcile = target.reconcile_recoverable(
        RecoverableReconciliationRequest(sandbox_id, SandboxPolicy().termination, evidence)
    )
    if problem in ("no-allocation", "pod-confirmed", "probe-confirmed"):
        assert asyncio.run(reconcile) == ()
        assert closes == (0 if problem == "no-allocation" else 1)
        # Without an allocation intent nothing was requested, so the engine is not contacted.
        assert (operations == []) is (problem == "no-allocation")
        assert ("checkpoint probe removal" in operations) is (problem == "probe-confirmed")
    else:
        with pytest.raises(TerminationVerificationError):
            asyncio.run(reconcile)
        assert closes == 0
        assert not any("removal" in operation for operation in operations)


def configuration() -> dict[str, object]:
    return {
        "Id": "a" * 64,
        "Image": "b" * 64,
        "Mounts": [],
        "Config": {
            "Labels": {
                "io.isolattice.sandbox": "sandbox",
                "io.isolattice.execution": "execution",
            },
            "User": "65534:65534",
            "WorkingDir": "/",
            "Volumes": None,
            "Env": [],
            "Entrypoint": ["/bin/echo"],
            "Cmd": ["hello"],
            "Tty": False,
            "OpenStdin": False,
            "Healthcheck": {"Test": ["NONE"]},
        },
        "HostConfig": {
            "NetworkMode": "none",
            "ReadonlyRootfs": True,
            "PidMode": "private",
            "IpcMode": "private",
            "UTSMode": "private",
            "CgroupMode": "private",
            "Privileged": False,
            "CapAdd": [],
            "CapDrop": ["CAP_KILL"],
            "SecurityOpt": ["no-new-privileges"],
            "Devices": [],
            "Binds": [],
            "LogConfig": {"Type": "none"},
            "RestartPolicy": {"Name": "no"},
        },
    }


@pytest.mark.parametrize(
    ("section", "key", "invalid"),
    [
        ("HostConfig", "NetworkMode", "host"),
        ("HostConfig", "ReadonlyRootfs", False),
        ("HostConfig", "PidMode", "host"),
        ("HostConfig", "IpcMode", "host"),
        ("HostConfig", "UTSMode", "host"),
        ("HostConfig", "CgroupMode", "host"),
        ("HostConfig", "Privileged", True),
        ("HostConfig", "CapAdd", ["CAP_SYS_ADMIN"]),
        ("HostConfig", "CapDrop", []),
        ("HostConfig", "SecurityOpt", []),
        ("HostConfig", "Devices", ["device"]),
        ("HostConfig", "Binds", ["/host:/host"]),
        ("HostConfig", "LogConfig", {"Type": "journald"}),
        ("HostConfig", "RestartPolicy", {"Name": "always"}),
        ("Config", "User", "0:0"),
        ("Config", "WorkingDir", "/other"),
        ("Config", "Volumes", {"/host": {}}),
        ("Config", "Env", ["HOST_SECRET=leaked"]),
        ("Config", "Entrypoint", ["/bin/other"]),
        ("Config", "Cmd", ["changed"]),
        ("Config", "Tty", True),
        ("Config", "OpenStdin", True),
        ("Config", "Healthcheck", {"Test": ["CMD", "probe"]}),
        ("", "Image", "c" * 64),
        ("", "Mounts", ["unexpected"]),
    ],
)
def test_effective_configuration_mismatch_fails_closed(
    section: str, key: str, invalid: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def check() -> None:
        session = podman._PodmanSession(engine())
        data = deepcopy(configuration())
        target = data if not section else data[section]
        assert isinstance(target, dict)
        target[key] = invalid

        async def inspect(_: Boundary) -> dict[str, object]:
            return data

        monkeypatch.setattr(session, "_inspect", inspect)
        with pytest.raises(SandboxCapabilityError):
            await session._validate(boundary(), ExecutionRequest(argv=("/bin/echo", "hello")))

    asyncio.run(check())


def test_valid_effective_configuration_is_accepted(monkeypatch: pytest.MonkeyPatch) -> None:
    async def check() -> None:
        session = podman._PodmanSession(engine())

        async def inspect(_: Boundary) -> dict[str, object]:
            return configuration()

        monkeypatch.setattr(session, "_inspect", inspect)
        await session._validate(boundary(), ExecutionRequest(argv=("/bin/echo", "hello")))

    asyncio.run(check())


@pytest.mark.parametrize("operation", ["signal", "remove"])
def test_foreign_container_is_never_signalled_or_removed(
    operation: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def check() -> None:
        session = podman._PodmanSession(engine())
        driver = podman._PodmanDriver(engine(), session, boundary())
        invoked = False

        async def inspect(_: Boundary) -> dict[str, object]:
            raise SandboxBackendError("ownership mismatch")

        async def invoke(*args: object, **kwargs: object) -> _cli.CommandResult:
            nonlocal invoked
            invoked = True
            return _cli.CommandResult(b"", b"", 0)

        monkeypatch.setattr(session, "_inspect", inspect)
        monkeypatch.setattr(podman, "_invoke", invoke)
        action = (
            driver.signal(TerminationSignalRequest(force=True))
            if operation == "signal"
            else driver.remove()
        )
        with pytest.raises(SandboxBackendError, match="ownership"):
            await action
        assert not invoked

    asyncio.run(check())


def test_uncertain_creation_does_not_adopt_a_same_named_container(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def check() -> None:
        session = podman._PodmanSession(engine())
        operations: list[str] = []

        async def invoke(
            _: object, operation: str, *args: object, **kwargs: object
        ) -> _cli.CommandResult:
            operations.append(operation)
            raise _cli.CommandError("injected transport failure", possibly_accepted=True)

        monkeypatch.setattr(podman, "_invoke", invoke)
        registered: list[Boundary] = []
        with pytest.raises(
            TerminationVerificationError, match="isolattice-sandbox-execution"
        ) as raised:
            await session.create_boundary(
                BoundaryCreationRequest(
                    ExecutionRequest(argv=("/bin/echo", "hello")),
                    "sandbox",
                    "execution",
                    registered.append,
                )
            )
        assert registered == []
        assert operations == ["container creation"]
        errors = exception_tree(raised.value)
        assert any("injected transport failure" in str(error) for error in errors)

    asyncio.run(check())


def test_uncertain_checkpoint_probe_is_not_deleted_by_name(monkeypatch: pytest.MonkeyPatch) -> None:
    operations: list[str] = []

    async def invoke(
        _: podman._Engine, operation: str, *args: str, **kwargs: object
    ) -> _cli.CommandResult:
        operations.append(operation)
        raise _cli.CommandError("injected late create", possibly_accepted=True)

    monkeypatch.setattr(podman, "_invoke", invoke)
    with pytest.raises(TerminationVerificationError, match="original identity"):
        asyncio.run(podman._probe_checkpoint(engine(), "b" * 32))
    assert operations == ["checkpoint probe creation"]


@pytest.mark.parametrize("uncertain", [False, True])
def test_checkpoint_probe_journals_intent_before_and_identity_after_creation(
    monkeypatch: pytest.MonkeyPatch, uncertain: bool
) -> None:
    sandbox_id, identifier = "b" * 32, "a" * 64
    operations: list[str] = []
    events: list[tuple[str, str | None, int]] = []

    async def record(resource: RecoveryResource) -> None:
        events.append((resource.kind, resource.identifier, len(operations)))

    async def invoke(
        _: podman._Engine, operation: str, *args: str, **kwargs: object
    ) -> _cli.CommandResult:
        operations.append(operation)
        if operation == "checkpoint probe creation":
            if uncertain:
                raise _cli.CommandError("injected late create", possibly_accepted=True)
            return _cli.CommandResult(identifier.encode(), b"", 0)
        assert operation == "checkpoint probe start"
        raise SandboxBackendError("injected start failure")

    async def remove(*args: object) -> None:
        operations.append("removal")

    monkeypatch.setattr(podman, "_invoke", invoke)
    monkeypatch.setattr(podman, "_remove_probe", remove)
    context = RecoveryContext("ab" * 32, record)
    with pytest.raises((TerminationVerificationError, SandboxBackendError)):
        asyncio.run(podman._probe_checkpoint(engine(), sandbox_id, context))
    if uncertain:
        assert events == [("checkpoint-probe-intent", None, 0)]
        assert operations == ["checkpoint probe creation"]
    else:
        assert events == [("checkpoint-probe-intent", None, 0), ("checkpoint-probe", identifier, 1)]
        assert operations == ["checkpoint probe creation", "checkpoint probe start", "removal"]
    assert all(kind.startswith("checkpoint-probe") for kind, _, _ in events)


def test_checkpoint_probe_cleanup_uses_its_original_container_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    identifier = "a" * 64
    sandbox_id = "b" * 32
    operations: list[tuple[str, tuple[str, ...]]] = []
    exists = True

    async def invoke(
        _: podman._Engine, operation: str, *args: str, **kwargs: object
    ) -> _cli.CommandResult:
        nonlocal exists
        operations.append((operation, args))
        if operation == "checkpoint probe creation":
            return _cli.CommandResult(identifier.encode(), b"", 0)
        if operation == "checkpoint probe start":
            raise SandboxBackendError("injected probe failure")
        if operation == "checkpoint probe existence":
            return _cli.CommandResult(b"", b"", 0 if exists else 1)
        if operation == "checkpoint probe inspection":
            return _cli.CommandResult(
                json.dumps(
                    {
                        "Id": identifier,
                        "Name": f"isolattice-{sandbox_id}-criu-probe",
                        "Config": {
                            "Labels": {
                                podman._OWNER_LABEL: sandbox_id,
                                podman._EXECUTION_LABEL: "criu-probe",
                            }
                        },
                    }
                ).encode(),
                b"",
                0,
            )
        assert operation == "checkpoint probe removal"
        assert args[-1] == identifier
        exists = False
        return _cli.CommandResult(b"", b"", 0)

    monkeypatch.setattr(podman, "_invoke", invoke)
    with pytest.raises(SandboxBackendError, match="injected probe failure"):
        asyncio.run(podman._probe_checkpoint(engine(), sandbox_id))
    assert not exists


@pytest.mark.parametrize("stream", ["stdout", "stderr"])
def test_control_output_at_limit_is_accepted(stream: str, monkeypatch: pytest.MonkeyPatch) -> None:
    async def check() -> None:
        executable = (
            str(Path(sys.base_prefix) / "python.exe") if os.name == "nt" else sys.executable
        )

        def command(_: podman._Engine, *args: str) -> tuple[str, ...]:
            code = f"import sys; sys.{stream}.buffer.write(b'x' * {_cli.MAX_CONTROL_OUTPUT})"
            return (executable, "-c", code)

        monkeypatch.setattr(podman._Engine, "command", command)
        result = await podman._invoke(engine(), "limit probe", timeout=5)
        output, other = (
            (result.stdout, result.stderr) if stream == "stdout" else (result.stderr, result.stdout)
        )
        assert output == b"x" * _cli.MAX_CONTROL_OUTPUT
        assert other == b""

    asyncio.run(check())


@pytest.mark.parametrize("stream", ["stdout", "stderr"])
def test_control_output_overflow_closes_client_pipes(
    stream: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def check() -> None:
        executable = (
            str(Path(sys.base_prefix) / "python.exe") if os.name == "nt" else sys.executable
        )
        processes: list[asyncio.subprocess.Process] = []
        original_reap = _cli.reap_client

        def command(_: podman._Engine, *args: str) -> tuple[str, ...]:
            code = (
                f"import sys, time\nout = sys.{stream}.buffer\n"
                f"out.write(b'x' * {_cli.MAX_CONTROL_OUTPUT + 1})\n"
                "out.flush()\ntime.sleep(10)"
            )
            return (executable, "-c", code)

        async def reap(process: asyncio.subprocess.Process, product: str) -> None:
            processes.append(process)
            await original_reap(process, product)

        monkeypatch.setattr(podman._Engine, "command", command)
        monkeypatch.setattr(_cli, "reap_client", reap)
        try:
            with pytest.raises(SandboxBackendError, match="control output exceeded"):
                await podman._invoke(engine(), "overflow probe", timeout=5)
            assert len(processes) == 1
            process = processes[0]
            assert process.returncode is not None
            assert process.stdout is not None
            assert process.stdout.at_eof()
            assert process.stderr is not None
            assert process.stderr.at_eof()
        finally:
            for process in processes:
                for reader in (process.stdout, process.stderr):
                    if reader is not None:
                        async with asyncio.timeout(5):
                            await reader.read()

    asyncio.run(check())


@pytest.mark.parametrize("stream", ["stdout", "stderr"])
@pytest.mark.parametrize("cleanup_fails", [False, True])
def test_oversized_creation_output_preserves_unknown_ownership(
    stream: str, cleanup_fails: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def check() -> None:
        session = podman._PodmanSession(engine())
        executable = (
            str(Path(sys.base_prefix) / "python.exe") if os.name == "nt" else sys.executable
        )
        original_reap = _cli.reap_client

        def command(_: podman._Engine, *args: str) -> tuple[str, ...]:
            return (executable, "-c", f"import sys; sys.{stream}.buffer.write(b'x' * 17)")

        async def reap(process: asyncio.subprocess.Process, product: str) -> None:
            await original_reap(process, product)
            if cleanup_fails:
                raise SandboxBackendError("injected client cleanup failure")

        monkeypatch.setattr(_cli, "MAX_CONTROL_OUTPUT", 16)
        monkeypatch.setattr(podman._Engine, "command", command)
        monkeypatch.setattr(_cli, "reap_client", reap)
        registered: list[Boundary] = []
        with pytest.raises((SandboxError, BaseExceptionGroup)) as raised:
            await session.create_boundary(
                BoundaryCreationRequest(
                    ExecutionRequest(argv=("/bin/echo", "hello")),
                    "sandbox",
                    "execution",
                    registered.append,
                )
            )

        errors = exception_tree(raised.value)
        assert any("control output exceeded" in str(error) for error in errors)
        if cleanup_fails:
            assert any("injected client cleanup failure" in str(error) for error in errors)
        assert registered == []
        assert any(
            isinstance(error, TerminationVerificationError)
            and "isolattice-sandbox-execution" in str(error)
            for error in errors
        )

    asyncio.run(check())


def test_creation_spawn_failure_is_not_reported_as_accepted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def check() -> None:
        session = podman._PodmanSession(engine())

        async def invoke(*args: object, **kwargs: object) -> _cli.CommandResult:
            raise _cli.CommandError("injected spawn failure", possibly_accepted=False)

        monkeypatch.setattr(podman, "_invoke", invoke)
        with pytest.raises(_cli.CommandError, match="injected spawn failure"):
            await session.create_boundary(
                BoundaryCreationRequest(
                    ExecutionRequest(argv=("/bin/echo", "hello")),
                    "sandbox",
                    "execution",
                    lambda _: None,
                )
            )

    asyncio.run(check())


@pytest.mark.parametrize("grouped", [False, True])
def test_interrupted_creation_preserves_cancellation_and_ownership_uncertainty(
    grouped: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def check() -> None:
        session = podman._PodmanSession(engine())

        async def invoke(*args: object, **kwargs: object) -> _cli.CommandResult:
            cancelled = asyncio.CancelledError("injected cancellation")
            if grouped:
                raise BaseExceptionGroup(
                    "injected cleanup failure",
                    [cancelled, SandboxBackendError("injected client cleanup failure")],
                )
            raise cancelled

        monkeypatch.setattr(podman, "_invoke", invoke)
        registered: list[Boundary] = []
        with pytest.raises((asyncio.CancelledError, BaseExceptionGroup)) as raised:
            await session.create_boundary(
                BoundaryCreationRequest(
                    ExecutionRequest(argv=("/bin/echo", "hello")),
                    "sandbox",
                    "execution",
                    registered.append,
                )
            )
        errors = exception_tree(raised.value)
        assert any(isinstance(error, asyncio.CancelledError) for error in errors)
        if grouped:
            assert any("injected client cleanup failure" in str(error) for error in errors)
        assert registered == []
        assert any(
            isinstance(error, TerminationVerificationError)
            and "isolattice-sandbox-execution" in str(error)
            for error in errors
        )

    asyncio.run(check())


def test_environment_file_is_removed_and_not_exposed_in_client_arguments(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def check() -> None:
        session = podman._PodmanSession(engine())
        observed_file: Path | None = None

        async def invoke(
            engine_value: podman._Engine, operation: str, *args: str, **kwargs: object
        ) -> _cli.CommandResult:
            nonlocal observed_file
            assert operation == "container creation"
            assert "sensitive-value" not in repr(args)
            observed_file = Path(args[args.index("--env-file") + 1])
            assert observed_file.is_file()
            return _cli.CommandResult(("a" * 64).encode(), b"", 0)

        async def validate(_: Boundary, request: ExecutionRequest) -> None:
            raise SandboxCapabilityError("injected configuration mismatch")

        monkeypatch.setattr(podman, "_invoke", invoke)
        monkeypatch.setattr(session, "_validate", validate)
        registered: list[Boundary] = []
        with pytest.raises(SandboxCapabilityError):
            await session.create_boundary(
                BoundaryCreationRequest(
                    ExecutionRequest(argv=("/bin/echo",), environment={"TOKEN": "sensitive-value"}),
                    "sandbox",
                    "execution",
                    registered.append,
                )
            )
        assert len(registered) == 1
        assert observed_file is not None
        assert not await asyncio.to_thread(observed_file.exists)

    asyncio.run(check())


def resource_configuration(limits: podman._Limits, request: ExecutionRequest) -> dict[str, object]:
    data = configuration()
    host = data["HostConfig"]
    config = data["Config"]
    assert isinstance(host, dict)
    assert isinstance(config, dict)
    host.update(
        Memory=67108864,
        MemorySwap=67108864,
        CpuPeriod=100000,
        CpuQuota=25000,
        PidsLimit=8,
        OomKillDisable=False,
    )
    command = limits.command(request, "execution")
    config["Entrypoint"] = [command[0]]
    config["Cmd"] = list(command[1:])
    return data


@pytest.mark.parametrize(
    ("key", "invalid"),
    [
        ("Memory", 134217728),
        ("MemorySwap", -1),
        ("CpuPeriod", 200000),
        ("CpuQuota", 50000),
        ("PidsLimit", 0),
        ("OomKillDisable", True),
    ],
)
def test_resource_configuration_mismatch_is_rejected(
    key: str, invalid: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def check() -> None:
        limits = podman._Limits(67108864, 25000, 8)
        session = podman._PodmanSession(engine(), limits)
        request = ExecutionRequest(argv=("/bin/echo", "hello"))
        data = resource_configuration(limits, request)
        host = data["HostConfig"]
        assert isinstance(host, dict)
        host[key] = invalid

        async def inspect(_: Boundary) -> dict[str, object]:
            return data

        monkeypatch.setattr(session, "_inspect", inspect)
        with pytest.raises(SandboxCapabilityError, match="resource"):
            await session._validate(boundary(), request)

    asyncio.run(check())


def test_resource_flags_and_bootstrap_are_inspected_before_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def check() -> None:
        limits = podman._Limits(67108864, 25000, 8)
        session = podman._PodmanSession(engine(), limits)
        request = ExecutionRequest(argv=("/bin/echo", "hello; not a shell command"))
        observed: list[str] = []

        async def invoke(
            _: podman._Engine, operation: str, *args: str, **kwargs: object
        ) -> _cli.CommandResult:
            assert operation == "container creation"
            observed.extend(args)
            return _cli.CommandResult(b"a" * 64, b"", 0)

        async def inspect(_: Boundary) -> dict[str, object]:
            return resource_configuration(limits, request)

        monkeypatch.setattr(podman, "_invoke", invoke)
        monkeypatch.setattr(session, "_inspect", inspect)
        registered: list[Boundary] = []
        created = await session.create_boundary(
            BoundaryCreationRequest(request, "sandbox", "execution", registered.append)
        )
        assert registered == [created]
        for flag, value in {
            "--memory": "67108864",
            "--memory-swap": "67108864",
            "--cpu-period": "100000",
            "--cpu-quota": "25000",
            "--pids-limit": "8",
        }.items():
            assert observed[observed.index(flag) + 1] == value
        command = limits.command(request, "execution")
        assert command[0:2] == ("/bin/sh", "-c")
        assert command[-2:] == request.argv
        assert "/sys/fs/cgroup/memory.max" in command[2]
        assert "/sys/fs/cgroup/memory.swap.max" in command[2]
        assert "/sys/fs/cgroup/cpu.max" in command[2]
        assert "/sys/fs/cgroup/pids.max" in command[2]

    asyncio.run(check())


@pytest.mark.parametrize(
    "values",
    [
        {"memory_bytes": 1024},
        {"memory_bytes": 2**63},
        {"cpu_cores": 0.001},
        {"cpu_cores": 0.333333},
        {"cpu_cores": 1e15},
        {"process_limit": 2**63},
    ],
)
def test_unrepresentable_resource_budgets_are_rejected(values: dict[str, Any]) -> None:
    policy = SandboxPolicy(**values)
    with pytest.raises(SandboxCapabilityError):
        podman._Limits.from_policy(policy)


@pytest.mark.parametrize("version", ["v1", "v2"])
@pytest.mark.parametrize("controllers", [frozenset(), frozenset({"memory", "cpu", "pids"})])
def test_resource_capabilities_require_v2_and_delegated_controllers(
    version: str, controllers: frozenset[str]
) -> None:
    configured = replace(engine(), cgroup_version=version, controllers=controllers)
    report = podman._report(True, engine=configured)
    expected = (
        CapabilityState.SUPPORTED
        if version == "v2" and controllers
        else CapabilityState.UNSUPPORTED
    )
    for capability in (Capability.MEMORY_LIMIT, Capability.CPU_LIMIT, Capability.PROCESS_LIMIT):
        assert report.capabilities[capability].state is expected
    assert report.capabilities[Capability.RESOURCE_LIMITS].state is not CapabilityState.SUPPORTED


@pytest.mark.parametrize("missing", ["memory", "cpu", "pids"])
def test_missing_controller_rejects_resource_policy(
    missing: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def check() -> None:
        backend = PodmanBackend(PodmanBackendConfiguration(connection="explicit", image="local"))

        async def probe() -> podman._Engine:
            return replace(
                engine(),
                cgroup_version="v2",
                controllers=frozenset({"memory", "cpu", "pids"} - {missing}),
            )

        monkeypatch.setattr(backend, "_probe", probe)
        with pytest.raises(SandboxCapabilityError, match=missing):
            await backend.prepare(
                PreparationRequest(
                    SandboxPolicy(
                        memory_bytes=67108864,
                        cpu_cores=0.25,
                        process_limit=8,
                    ),
                    "sandbox",
                )
            )

    asyncio.run(check())


@pytest.mark.parametrize("allow_rootful", [False, True])
def test_rootful_engine_requires_explicit_opt_in(
    allow_rootful: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def check() -> None:
        backend = PodmanBackend(
            PodmanBackendConfiguration(
                connection="explicit",
                image="local",
                allow_rootful=allow_rootful,
                executable="podman",
            )
        )

        async def invoke(
            _: podman._Engine, operation: str, *args: str, **kwargs: object
        ) -> _cli.CommandResult:
            if operation == "security discovery":
                host = {
                    "security": {
                        "rootless": False,
                        "seccompEnabled": True,
                        "capabilities": "CAP_KILL",
                    },
                    "cgroupVersion": "v2",
                    "cgroupControllers": ["memory", "cpu", "pids"],
                }
                return _cli.CommandResult(json.dumps(host).encode(), b"", 0)
            assert operation == "local image discovery"
            assert allow_rootful
            return _cli.CommandResult(b"b" * 64, b"", 0)

        monkeypatch.setattr(podman, "_invoke", invoke)
        if allow_rootful:
            configured = await backend._probe()
            assert not configured.rootless
        else:
            with pytest.raises(SandboxCapabilityError, match="rootless"):
                await backend._probe()

    asyncio.run(check())


@pytest.mark.parametrize("reply", ["valid", "wrong", "missing", "timeout", "cancelled"])
def test_resource_startup_handshake_and_failed_client_cleanup(
    reply: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def check() -> None:
        limits = podman._Limits(cpu_quota=25000)
        session = podman._PodmanSession(
            replace(engine(), command_timeout=1 if reply == "timeout" else 5), limits
        )
        executable = (
            str(Path(sys.base_prefix) / "python.exe") if os.name == "nt" else sys.executable
        )
        marker = limits.marker("execution")
        processes: list[asyncio.subprocess.Process] = []
        started = asyncio.Event()
        original_spawn = asyncio.create_subprocess_exec

        def command(_: podman._Engine, *args: str) -> tuple[str, ...]:
            if reply == "valid":
                code = f"import sys; sys.stdout.buffer.write({marker!r} + b'PAYLOAD')"
            elif reply == "wrong":
                code = f"import sys; sys.stdout.buffer.write(b'x' * {len(marker)})"
            elif reply == "missing":
                code = "pass"
            else:
                code = "import time; time.sleep(30)"
            return (executable, "-c", code)

        async def spawn(
            *args: str, stdin: int, stdout: int, stderr: int, limit: int
        ) -> asyncio.subprocess.Process:
            process = await original_spawn(
                *args, stdin=stdin, stdout=stdout, stderr=stderr, limit=limit
            )
            processes.append(process)
            started.set()
            return process

        monkeypatch.setattr(podman._Engine, "command", command)
        monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
        task = asyncio.create_task(
            session.start_boundary(
                BoundaryStartRequest(boundary(), ExecutionRequest(argv=("/bin/echo", "hello")))
            )
        )
        if reply == "cancelled":
            await started.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        elif reply == "valid":
            process = await task
            stdout, _ = await process.communicate()
            assert stdout == b"PAYLOAD"
        else:
            with pytest.raises((SandboxCapabilityError, SandboxExecutionError)):
                await task
        assert len(processes) == 1
        assert processes[0].returncode is not None
        assert processes[0].stdout is not None
        assert processes[0].stdout.at_eof()
        assert processes[0].stderr is not None
        assert processes[0].stderr.at_eof()

    asyncio.run(check())


def test_control_client_spawn_is_inside_its_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    async def check() -> None:
        cancelled = asyncio.Event()

        async def spawn(*args: object, **kwargs: object) -> asyncio.subprocess.Process:
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()
            raise AssertionError("unreachable")

        monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
        with pytest.raises(_cli.CommandError, match="client startup") as raised:
            await podman._invoke(replace(engine(), command_timeout=0.02), "creation")
        assert raised.value.possibly_accepted
        assert cancelled.is_set()

    asyncio.run(check())


def test_control_spawn_and_io_share_one_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    async def check() -> None:
        executable = (
            str(Path(sys.base_prefix) / "python.exe") if os.name == "nt" else sys.executable
        )
        original_spawn = asyncio.create_subprocess_exec

        def command(_: podman._Engine, *args: str) -> tuple[str, ...]:
            return (executable, "-c", "import time; time.sleep(0.25); print('completed')")

        async def spawn(
            *args: str, stdin: int, stdout: int, stderr: int, limit: int
        ) -> asyncio.subprocess.Process:
            await asyncio.sleep(0.1)
            return await original_spawn(
                *args, stdin=stdin, stdout=stdout, stderr=stderr, limit=limit
            )

        monkeypatch.setattr(podman._Engine, "command", command)
        monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
        with pytest.raises(_cli.CommandError, match="deadline"):
            await podman._invoke(replace(engine(), command_timeout=0.3), "control operation")

    asyncio.run(check())


def _states(*states: dict[str, object]) -> list[dict[str, object]]:
    return [{"State": state} for state in states]


_RUNNING: dict[str, object] = {"Status": "running", "Running": True, "Pid": 42}
_STOPPED: dict[str, object] = {"Status": "stopped", "Running": False, "Pid": 42}
_EXITED: dict[str, object] = {"Status": "exited", "Running": False, "Pid": 0, "ExitCode": 3}


@pytest.mark.parametrize("settles", [True, False])
def test_exit_code_waits_a_bounded_time_for_the_recorded_exit(
    settles: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def check() -> None:
        session = podman._PodmanSession(engine())
        observed = _states(_RUNNING, _STOPPED, _EXITED) if settles else []

        async def exists(_: object) -> bool:
            return True

        async def inspect(_: Boundary) -> dict[str, object]:
            return observed.pop(0) if observed else {"State": _RUNNING}

        monkeypatch.setattr(podman._PodmanDriver, "exists", exists)
        monkeypatch.setattr(session, "_inspect", inspect)
        monkeypatch.setattr(podman, "_EXIT_SETTLE_SECONDS", 0.2)
        monkeypatch.setattr(podman, "_EXIT_SETTLE_INTERVAL", 0.01)
        if settles:
            assert await session.exit_code(ExitCodeRequest(boundary(), 3)) == 3
        else:
            with pytest.raises(SandboxExecutionError, match="without an exited container"):
                await session.exit_code(ExitCodeRequest(boundary(), 3))

    asyncio.run(check())


_CHECKPOINTED: dict[str, object] = {
    "Status": "exited",
    "Running": False,
    "Pid": 101767,
    "ExitCode": 0,
    "Checkpointed": True,
}


@pytest.mark.parametrize(
    ("state", "expected"),
    [
        (_CHECKPOINTED, BoundaryState.EXITED),
        ({**_CHECKPOINTED, "Checkpointed": False}, BoundaryState.UNKNOWN),
        ({**_CHECKPOINTED, "Running": True}, BoundaryState.RUNNING),
        ({**_CHECKPOINTED, "ExitCode": None}, BoundaryState.UNKNOWN),
    ],
)
def test_container_stopped_by_a_checkpoint_is_observed_as_exited(
    state: dict[str, object], expected: BoundaryState, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def check() -> None:
        session = podman._PodmanSession(engine())
        driver = podman._PodmanDriver(engine(), session, boundary())

        async def exists(_: object) -> bool:
            return True

        async def inspect(_: Boundary) -> dict[str, object]:
            return {"State": state}

        monkeypatch.setattr(podman._PodmanDriver, "exists", exists)
        monkeypatch.setattr(session, "_inspect", inspect)
        # A checkpoint keeps the stale Pid; only Podman's Checkpointed flag proves the stop.
        assert (await driver.observe()).state is expected

    asyncio.run(check())


@pytest.mark.parametrize(
    ("runtime", "tcp"),
    [("crun", True), ("/usr/bin/crun", True), ("runc", False), ("/usr/local/bin/runc", False)],
)
@pytest.mark.parametrize("leave_running", [True, False])
def test_checkpoint_and_restore_flags_keep_the_owned_name(
    leave_running: bool, runtime: str, tcp: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def check() -> None:
        session = podman._PodmanSession(engine())
        session._checkpoints = True
        calls: list[tuple[object, ...]] = []
        archive = tmp_path / "checkpoint.tar"

        async def observe(_: object) -> Observation:
            return Observation(BoundaryState.RUNNING)

        async def environment() -> dict[str, str]:
            return {"oci.runtime": runtime}

        async def invoke(_: object, operation: str, *args: object, **__: object) -> object:
            calls.append(args)
            if operation == "container checkpoint":
                archive.write_bytes(b"archive")
                return _cli.CommandResult(b"", b"", 0)
            raise _cli.CommandError("refused", possibly_accepted=False)

        monkeypatch.setattr(podman._PodmanDriver, "observe", observe)
        monkeypatch.setattr(session, "artifact_environment", environment)
        monkeypatch.setattr(podman, "_invoke", invoke)
        monkeypatch.setattr(podman, "_inspect_checkpoint", lambda *_: podman._Checkpoint(0, None))
        await session.checkpoint(
            BoundaryCheckpointRequest(boundary(), archive, leave_running=leave_running)
        )
        with pytest.raises(_cli.CommandError):
            await session.restore_boundary(
                BoundaryRestoreRequest(archive, "a" * 32, "b" * 32, lambda _: None)
            )
        checkpoint, restore = calls
        assert ("--leave-running" in checkpoint) is leave_running
        # Only runtimes that close TCP on restore may dump established connections;
        # runc rejects --tcp-close, so its dumps refuse established TCP instead.
        assert ("--tcp-established" in checkpoint) is tcp
        assert ("--tcp-close" in restore) is tcp
        assert "--name" in restore
        # Podman refuses --tcp-established together with --name on restore.
        assert "--tcp-established" not in restore
        assert "--ignore-volumes" not in checkpoint
        assert "--ignore-volumes" not in restore

    asyncio.run(check())


_ORIGINAL = f"isolattice-{'c' * 32}-{'d' * 32}"
_RESTORED_ID = "e" * 64


def _keep_session(
    monkeypatch: pytest.MonkeyPatch,
    calls: list[tuple[object, ...]],
    *,
    runtime: str = "crun",
    original_exists: bool = False,
    rename_fails: bool = False,
    renamed: bool = False,
    workspace: bool = False,
) -> podman._PodmanSession:
    session = podman._PodmanSession(engine(), sandbox_id="a" * 32)
    session._checkpoints = True
    if workspace:
        session._volume = f"isolattice-{'a' * 32}-workspace"
        session._volume_ready = True

    async def owned(kind: str, name: str) -> dict[str, object]:
        return {"Name": name}

    async def environment() -> dict[str, str]:
        return {"oci.runtime": runtime}

    async def validate(_: Boundary, __: object) -> None:
        return None

    async def invoke(_: object, operation: str, *args: object, **__: object) -> object:
        calls.append(args)
        if operation == "checkpointed container check":
            return _cli.CommandResult(b"", b"", 0 if original_exists else 1)
        if operation == "container restore":
            return _cli.CommandResult(_RESTORED_ID.encode() + b"\n", b"", 0)
        if operation == "restored container rename":
            if rename_fails:
                raise _cli.CommandError("rename failed", possibly_accepted=True)
            return _cli.CommandResult(b"", b"", 0)
        if operation == "restored container rename check":
            name = f"isolattice-{'a' * 32}-{'b' * 32}" if renamed else _ORIGINAL
            return _cli.CommandResult(json.dumps(name).encode(), b"", 0)
        raise AssertionError(operation)

    monkeypatch.setattr(session, "_owned", owned)
    monkeypatch.setattr(session, "artifact_environment", environment)
    monkeypatch.setattr(session, "_validate", validate)
    monkeypatch.setattr(podman, "_invoke", invoke)
    monkeypatch.setattr(
        podman, "_inspect_checkpoint", lambda *_: podman._Checkpoint(None, _ORIGINAL)
    )
    return session


def test_keeping_connections_restores_under_the_checkpointed_name_then_renames(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def check() -> None:
        calls: list[tuple[object, ...]] = []
        session = _keep_session(monkeypatch, calls)
        registered: list[Boundary] = []
        restored = await session.restore_boundary(
            BoundaryRestoreRequest(
                tmp_path / "c.tar", "a" * 32, "b" * 32, registered.append, keep_connections=True
            )
        )
        assert registered == [restored]
        assert restored.boundary_id == _RESTORED_ID
        assert restored.name == f"isolattice-{'a' * 32}-{'b' * 32}"
        exists, restore, rename = calls
        assert exists == ("container", "exists", _ORIGINAL)
        assert "--tcp-established" in restore
        assert "--name" not in restore
        assert "--tcp-close" not in restore
        assert rename == ("rename", _RESTORED_ID, restored.name)

    asyncio.run(check())


@pytest.mark.parametrize("renamed", [True, False])
def test_failed_rename_keeps_the_restored_container_owned(
    renamed: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def check() -> None:
        calls: list[tuple[object, ...]] = []
        session = _keep_session(monkeypatch, calls, rename_fails=True, renamed=renamed)
        registered: list[Boundary] = []
        with pytest.raises(_cli.CommandError, match="rename failed"):
            await session.restore_boundary(
                BoundaryRestoreRequest(
                    tmp_path / "c.tar", "a" * 32, "b" * 32, registered.append, keep_connections=True
                )
            )
        # Registered before the rename, under whichever name the container really has.
        [owned] = registered
        assert owned.boundary_id == _RESTORED_ID
        assert owned.name == (f"isolattice-{'a' * 32}-{'b' * 32}" if renamed else _ORIGINAL)

    asyncio.run(check())


@pytest.mark.parametrize(
    ("changes", "error", "message"),
    [
        ({"runtime": "runc"}, SandboxCapabilityError, "needs the crun OCI runtime"),
        ({"runtime": "/usr/bin/runc"}, SandboxCapabilityError, "needs the crun OCI runtime"),
        ({"original_exists": True}, SandboxExecutionError, "still exists"),
    ],
)
def test_keeping_connections_refuses_before_restoring(
    changes: dict[str, Any],
    error: type[Exception],
    message: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def check() -> None:
        calls: list[tuple[object, ...]] = []
        session = _keep_session(monkeypatch, calls, **changes)
        registered: list[Boundary] = []
        with pytest.raises(error, match=message):
            await session.restore_boundary(
                BoundaryRestoreRequest(
                    tmp_path / "c.tar", "a" * 32, "b" * 32, registered.append, keep_connections=True
                )
            )
        assert registered == []
        assert not any("restore" in call for call in calls)

    asyncio.run(check())


def test_keeping_connections_needs_an_isolattice_checkpoint_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def check() -> None:
        calls: list[tuple[object, ...]] = []
        session = _keep_session(monkeypatch, calls)
        for name in (None, "other", f"{_ORIGINAL}x"):
            monkeypatch.setattr(
                podman, "_inspect_checkpoint", lambda *_, n=name: podman._Checkpoint(None, n)
            )
            with pytest.raises(SandboxArtifactError, match="no Isolattice container name"):
                await session.restore_boundary(
                    BoundaryRestoreRequest(
                        tmp_path / "c.tar",
                        "a" * 32,
                        "b" * 32,
                        lambda _: None,
                        keep_connections=True,
                    )
                )
        assert calls == []

    asyncio.run(check())


def test_workspace_checkpoints_leave_the_volume_with_the_instance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def check() -> None:
        calls: list[tuple[object, ...]] = []
        session = _keep_session(monkeypatch, calls, workspace=True)
        inspected: list[object] = []

        def inspect(_: Path, workspace: object = None) -> podman._Checkpoint:
            inspected.append(workspace)
            return podman._Checkpoint(None, _ORIGINAL)

        monkeypatch.setattr(podman, "_inspect_checkpoint", inspect)
        await session.restore_boundary(
            BoundaryRestoreRequest(tmp_path / "c.tar", "a" * 32, "b" * 32, lambda _: None)
        )
        [restore] = calls
        assert "--ignore-volumes" in restore
        assert inspected == [session._volume]

    asyncio.run(check())
