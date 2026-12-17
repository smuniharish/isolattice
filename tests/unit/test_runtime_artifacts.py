"""Runtime artifact, workspace and session-ownership contracts with test doubles.

These tests prove manifest integrity, archive validation and lifecycle wiring;
they do not prove any backend's isolation or snapshot fidelity.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import io
import json
import tarfile
import threading
from pathlib import Path
from typing import override

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from isolattice import (
    ArtifactExistenceRequest,
    ArtifactFetch,
    ArtifactKind,
    ArtifactManifest,
    ArtifactSigner,
    ArtifactSigningRequest,
    ArtifactVerifier,
    CancellationRequest,
    Capability,
    CheckpointRequest,
    CheckpointRestoreRequest,
    EventKind,
    EventSink,
    ExecutionRequest,
    LocalArtifactStore,
    LocalArtifactStoreConfiguration,
    ResourceBudget,
    Sandbox,
    SandboxArtifactError,
    SandboxBackendError,
    SandboxCapabilityError,
    SandboxConfiguration,
    SandboxCreateRequest,
    SandboxEvent,
    SandboxPolicy,
    SandboxStateError,
    SignatureVerification,
    SnapshotRequest,
    TerminationPolicy,
    TerminationVerificationError,
    WorkspaceExportRequest,
    WorkspaceImportRequest,
    _artifacts,
)
from isolattice.backend import (
    Backend,
    Boundary,
    BoundaryCheckpointRequest,
    BoundaryRestoreRequest,
    BoundaryStartRequest,
)
from tests.unit.test_async_runtime import FakeBackend, FakeSession, exceptions
from tests.unit.test_async_runtime import request as make_request


class WorkspaceSession(FakeSession):
    def __init__(self, root: Path) -> None:
        super().__init__()
        self.root = root
        self.closed = 0
        self.fail_close = False
        self.fail_import = False
        self.checkpoints: list[Path] = []
        self.leave_running: list[bool] = []
        self.restored: list[bytes] = []
        self.kept_connections: list[bool] = []
        self.restored_event = asyncio.Event()

    @property
    def workspace_path(self) -> str | None:
        return "/workspace"

    async def close(self) -> None:
        self.closed += 1
        if self.fail_close:
            raise RuntimeError("injected session close failure")

    async def export_workspace(self, request: WorkspaceExportRequest, /) -> None:
        destination = request.destination

        def write() -> None:
            with tarfile.open(destination, "w") as bundle:
                for path in sorted(self.root.rglob("*")):
                    bundle.add(path, path.relative_to(self.root).as_posix(), recursive=False)

        await asyncio.to_thread(write)

    async def import_workspace(self, request: WorkspaceImportRequest, /) -> None:
        source = request.source
        if self.fail_import:
            raise RuntimeError("injected import failure")

        def extract() -> None:
            with tarfile.open(source, "r:") as bundle:
                bundle.extractall(self.root, filter="data")

        await asyncio.to_thread(extract)

    async def checkpoint(self, checkpoint: BoundaryCheckpointRequest, /) -> None:
        boundary = checkpoint.boundary
        destination = checkpoint.destination
        leave_running = checkpoint.leave_running
        await asyncio.to_thread(
            destination.write_bytes, b"checkpoint:" + boundary.boundary_id.encode()
        )
        self.checkpoints.append(destination)
        self.leave_running.append(leave_running)

    @override
    async def start_boundary(self, start: BoundaryStartRequest, /) -> asyncio.subprocess.Process:
        boundary = start.boundary
        request = start.execution
        if boundary.restore_source is not None:
            request = make_request("import time; time.sleep(30)")
        return await super().start_boundary(BoundaryStartRequest(boundary, request))

    async def restore_boundary(self, restore: BoundaryRestoreRequest, /) -> Boundary:
        source = restore.source
        sandbox_id = restore.sandbox_id
        execution_id = restore.execution_id
        register = restore.register
        keep_connections = restore.keep_connections
        self.kept_connections.append(keep_connections)
        self.restored.append(await asyncio.to_thread(source.read_bytes))
        self.restored_event.set()
        boundary = Boundary(
            execution_id, "restored", sandbox_id, execution_id, restore_source=source
        )
        register(boundary)
        return boundary


def workspace_policy() -> SandboxPolicy:
    return SandboxPolicy(workspace=True)


class RecordingSink(EventSink):
    def __init__(self) -> None:
        self.events: list[SandboxEvent] = []

    def emit(self, event: SandboxEvent) -> None:
        self.events.append(event)


class HmacArtifactSigner(ArtifactSigner):
    @property
    @override
    def algorithm(self) -> str:
        return "HMAC-SHA256-TEST"

    @property
    @override
    def key_id(self) -> str:
        return "test-key"

    @override
    async def sign(self, request: ArtifactSigningRequest, /) -> bytes:
        payload = request.payload
        return hmac.digest(b"test-only-key", payload, hashlib.sha256)


class HmacArtifactVerifier(ArtifactVerifier):
    @property
    @override
    def algorithm(self) -> str:
        return "HMAC-SHA256-TEST"

    @property
    @override
    def key_id(self) -> str:
        return "test-key"

    @override
    async def verify(self, verification: SignatureVerification, /) -> bool:
        payload = verification.payload
        signature = verification.signature
        expected = hmac.digest(b"test-only-key", payload, hashlib.sha256)
        return hmac.compare_digest(expected, signature)


def owner(
    backend: Backend,
    store: LocalArtifactStore | None,
    tmp_path: Path,
    sink: EventSink | None = None,
) -> Sandbox:
    staging = tmp_path / "staging"
    staging.mkdir(exist_ok=True)
    return Sandbox(
        SandboxConfiguration(
            backend=backend, artifact_store=store, event_sink=sink, staging_directory=staging
        )
    )


def store(tmp_path: Path) -> LocalArtifactStore:
    root = tmp_path / "store"
    root.mkdir(exist_ok=True)
    return LocalArtifactStore(LocalArtifactStoreConfiguration(root))


def test_policy_validates_new_budgets_and_required_settings() -> None:
    with pytest.raises(ValueError, match="at least one"):
        ResourceBudget()
    with pytest.raises(ValueError, match="memory_bytes must be positive"):
        ResourceBudget(memory_bytes=0)
    with pytest.raises(TypeError):
        SandboxPolicy(instance_budget=object())  # pyrefly: ignore[bad-argument-type]
    with pytest.raises(ValueError, match="scratch_bytes must be positive"):
        SandboxPolicy(scratch_bytes=0)
    with pytest.raises(ValueError, match="scratch_inodes must be positive"):
        SandboxPolicy(scratch_bytes=1024, scratch_inodes=0)
    with pytest.raises(ValueError, match="set scratch_bytes too"):
        SandboxPolicy(scratch_inodes=64)
    assert SandboxPolicy(scratch_bytes=1024, scratch_inodes=64).scratch_inodes == 64
    with pytest.raises(ValueError, match="workspace_bytes must be positive"):
        SandboxPolicy(workspace=True, workspace_bytes=0)
    with pytest.raises(TypeError):
        SandboxPolicy(workspace=True, workspace_bytes=True)
    with pytest.raises(ValueError, match="set workspace=True too"):
        SandboxPolicy(workspace_bytes=4096)
    capped = SandboxPolicy(
        workspace=True,
        workspace_bytes=4096,
        required_capabilities=(Capability.WORKSPACE, Capability.DISK_LIMIT),
    )
    assert capped.workspace_bytes == 4096
    for capability in (
        Capability.INSTANCE_LIMITS,
        Capability.DISK_LIMIT,
        Capability.WORKSPACE,
        Capability.SNAPSHOTS,
    ):
        with pytest.raises(ValueError, match=capability.value):
            SandboxPolicy(required_capabilities=(capability,))
    SandboxPolicy(
        instance_budget=ResourceBudget(process_limit=4),
        scratch_bytes=1024,
        workspace=True,
        required_capabilities=(
            Capability.INSTANCE_LIMITS,
            Capability.DISK_LIMIT,
            Capability.WORKSPACE,
            Capability.SNAPSHOTS,
        ),
    )


def test_snapshot_round_trip_verifies_and_restores(tmp_path: Path) -> None:
    source_root = tmp_path / "source"
    (source_root / "nested").mkdir(parents=True)
    (source_root / "nested" / "data.txt").write_text("state")
    target_root = tmp_path / "target"
    target_root.mkdir()
    artifacts = store(tmp_path)
    sink = RecordingSink()

    async def check() -> None:
        source = WorkspaceSession(source_root)
        async with (
            owner(FakeBackend(source), artifacts, tmp_path, sink) as sandbox,
            await sandbox.create(SandboxCreateRequest(policy=workspace_policy())) as instance,
        ):
            assert instance.workspace_path == "/workspace"
            manifest = await instance.snapshot(SnapshotRequest("runs/base"))
            with pytest.raises(SandboxArtifactError, match="already exists"):
                await instance.snapshot(SnapshotRequest("runs/base"))
        assert source.closed == 1
        assert manifest.kind is ArtifactKind.WORKSPACE_SNAPSHOT
        assert manifest.backend == "fake"
        assert manifest.archive == "runs/base"
        assert manifest.size == (artifacts.root / "runs" / "base").stat().st_size
        assert sorted(path.name for path in (artifacts.root / "runs").iterdir()) == [
            "base",
            "base.manifest.json",
        ]
        assert list((tmp_path / "staging").iterdir()) == []
        target = WorkspaceSession(target_root)
        async with (
            owner(FakeBackend(target), artifacts, tmp_path, sink) as sandbox,
            await sandbox.create(
                SandboxCreateRequest(policy=workspace_policy(), workspace_snapshot="runs/base")
            ),
        ):
            assert (target_root / "nested" / "data.txt").read_text() == "state"
        assert list((tmp_path / "staging").iterdir()) == []
        kinds = [event.kind for event in sink.events]
        assert EventKind.ARTIFACT_PUBLISHED in kinds
        assert EventKind.ARTIFACT_RESTORED in kinds
        published = next(e for e in sink.events if e.kind is EventKind.ARTIFACT_PUBLISHED)
        assert published.detail["key"] == "runs/base"
        assert published.detail["artifact_kind"] == "workspace-snapshot"

    asyncio.run(check())


def test_stalled_snapshot_keeps_session_owned_after_close_deadline(tmp_path: Path) -> None:
    class GatedSession(WorkspaceSession):
        def __init__(self, root: Path) -> None:
            super().__init__(root)
            self.export_started = asyncio.Event()
            self.finish_export = asyncio.Event()

        @override
        async def export_workspace(self, request: WorkspaceExportRequest, /) -> None:
            self.export_started.set()
            await self.finish_export.wait()
            await super().export_workspace(request)

    async def check() -> None:
        root = tmp_path / "workspace"
        root.mkdir()
        session = GatedSession(root)
        async with owner(FakeBackend(session), store(tmp_path), tmp_path) as sandbox:
            instance = await sandbox.create(
                SandboxCreateRequest(
                    policy=SandboxPolicy(
                        workspace=True,
                        termination=TerminationPolicy(cleanup_deadline=0.1),
                    )
                )
            )
            snapshot = asyncio.create_task(instance.snapshot(SnapshotRequest("workspace")))
            await asyncio.wait_for(session.export_started.wait(), 2)
            with pytest.raises(SandboxStateError, match="taking a cold snapshot"):
                await instance.start(make_request("pass"))
            with pytest.raises(SandboxStateError, match="taking a cold snapshot"):
                await instance.restore(CheckpointRestoreRequest("missing"))
            closing = asyncio.create_task(instance.close())
            try:
                with pytest.raises(BaseExceptionGroup, match="cleanup failed"):
                    await asyncio.wait_for(asyncio.shield(closing), 1)
                assert session.closed == 0
                assert instance.state == "failed"
                session.finish_export.set()
                await snapshot
                await instance.close()
                assert session.closed == 1
                assert list((tmp_path / "staging").iterdir()) == []
            finally:
                session.finish_export.set()
                await asyncio.gather(snapshot, closing, return_exceptions=True)

    asyncio.run(check())


def test_failed_snapshot_staging_cleanup_is_retained_for_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def check() -> None:
        root = tmp_path / "workspace"
        root.mkdir()
        session = WorkspaceSession(root)
        original_unstage = _artifacts.unstage
        failing = True

        async def unstage(path: Path) -> None:
            if failing:
                raise OSError("injected staging cleanup failure")
            await original_unstage(path)

        monkeypatch.setattr(_artifacts, "unstage", unstage)
        async with owner(FakeBackend(session), store(tmp_path), tmp_path) as sandbox:
            instance = await sandbox.create(SandboxCreateRequest(policy=workspace_policy()))
            try:
                with pytest.raises(OSError, match="injected staging cleanup failure"):
                    await instance.snapshot(SnapshotRequest("workspace"))
                with pytest.raises(BaseExceptionGroup, match="cleanup failed"):
                    await instance.close()
                assert session.closed == 0
                assert list((tmp_path / "staging").iterdir())
            finally:
                failing = False
            await instance.close()
            assert session.closed == 1
            assert list((tmp_path / "staging").iterdir()) == []

    asyncio.run(check())


def test_signed_snapshot_restores_with_explicit_trusted_key(tmp_path: Path) -> None:
    source_root = tmp_path / "signed-source"
    source_root.mkdir()
    (source_root / "data.txt").write_text("signed state")
    target_root = tmp_path / "signed-target"
    target_root.mkdir()
    artifacts = store(tmp_path)
    staging = tmp_path / "staging"
    staging.mkdir()
    signer = HmacArtifactSigner()
    verifier = HmacArtifactVerifier()

    async def check() -> None:
        source = WorkspaceSession(source_root)
        async with (
            Sandbox(
                SandboxConfiguration(
                    backend=FakeBackend(source),
                    artifact_store=artifacts,
                    artifact_signer=signer,
                    trusted_artifact_verifiers={verifier.key_id: verifier},
                    require_signed_artifacts=True,
                    staging_directory=staging,
                )
            ) as sandbox,
            await sandbox.create(SandboxCreateRequest(policy=workspace_policy())) as instance,
        ):
            manifest = await instance.snapshot(SnapshotRequest("runs/signed"))
        assert manifest.signature is not None
        assert manifest.signature.algorithm == "HMAC-SHA256-TEST"
        assert manifest.signature.key_id == "test-key"

        target = WorkspaceSession(target_root)
        async with (
            Sandbox(
                SandboxConfiguration(
                    backend=FakeBackend(target),
                    artifact_store=artifacts,
                    trusted_artifact_verifiers={verifier.key_id: verifier},
                    require_signed_artifacts=True,
                    staging_directory=staging,
                )
            ) as sandbox,
            await sandbox.create(
                SandboxCreateRequest(policy=workspace_policy(), workspace_snapshot="runs/signed")
            ),
        ):
            assert (target_root / "data.txt").read_text() == "signed state"

    asyncio.run(check())


@pytest.mark.parametrize("tamper", ["signature", "manifest"])
def test_signed_snapshot_rejects_tampering_before_import(tmp_path: Path, tamper: str) -> None:
    source_root = tmp_path / "tamper-source"
    source_root.mkdir()
    (source_root / "data.txt").write_text("signed state")
    target_root = tmp_path / "tamper-target"
    target_root.mkdir()
    artifacts = store(tmp_path)
    staging = tmp_path / "staging"
    staging.mkdir()
    signer = HmacArtifactSigner()
    verifier = HmacArtifactVerifier()

    async def check() -> None:
        source = WorkspaceSession(source_root)
        async with (
            Sandbox(
                SandboxConfiguration(
                    backend=FakeBackend(source),
                    artifact_store=artifacts,
                    artifact_signer=signer,
                    trusted_artifact_verifiers={verifier.key_id: verifier},
                    require_signed_artifacts=True,
                    staging_directory=staging,
                )
            ) as sandbox,
            await sandbox.create(SandboxCreateRequest(policy=workspace_policy())) as instance,
        ):
            await instance.snapshot(SnapshotRequest("runs/tampered"))

        manifest_path = artifacts.root / "runs" / "tampered.manifest.json"
        record = json.loads(manifest_path.read_bytes())
        if tamper == "signature":
            record["signature"]["value"] = base64.b64encode(b"\0" * 64).decode("ascii")
        else:
            record["backend"] = "attacker-controlled"
        manifest_path.write_text(json.dumps(record))

        target = WorkspaceSession(target_root)
        async with Sandbox(
            SandboxConfiguration(
                backend=FakeBackend(target),
                artifact_store=artifacts,
                trusted_artifact_verifiers={verifier.key_id: verifier},
                require_signed_artifacts=True,
                staging_directory=staging,
            )
        ) as sandbox:
            with pytest.raises(SandboxArtifactError, match="signature is invalid"):
                await sandbox.create(
                    SandboxCreateRequest(
                        policy=workspace_policy(), workspace_snapshot="runs/tampered"
                    )
                )
        assert not list(target_root.iterdir())
        assert list(staging.iterdir()) == []

    asyncio.run(check())


def test_required_signature_rejects_unsigned_snapshot(tmp_path: Path) -> None:
    source_root = tmp_path / "unsigned-source"
    source_root.mkdir()
    target_root = tmp_path / "unsigned-target"
    target_root.mkdir()
    artifacts = store(tmp_path)
    verifier = HmacArtifactVerifier()

    async def check() -> None:
        source = WorkspaceSession(source_root)
        async with (
            owner(FakeBackend(source), artifacts, tmp_path) as sandbox,
            await sandbox.create(SandboxCreateRequest(policy=workspace_policy())) as instance,
        ):
            await instance.snapshot(SnapshotRequest("runs/unsigned"))

        target = WorkspaceSession(target_root)
        async with Sandbox(
            SandboxConfiguration(
                backend=FakeBackend(target),
                artifact_store=artifacts,
                trusted_artifact_verifiers={verifier.key_id: verifier},
                require_signed_artifacts=True,
                staging_directory=tmp_path / "staging",
            )
        ) as sandbox:
            with pytest.raises(SandboxArtifactError, match="unsigned"):
                await sandbox.create(
                    SandboxCreateRequest(
                        policy=workspace_policy(), workspace_snapshot="runs/unsigned"
                    )
                )
        assert not list(target_root.iterdir())

    asyncio.run(check())


def test_required_signature_publication_without_signer_fails_closed(tmp_path: Path) -> None:
    source_root = tmp_path / "required-source"
    source_root.mkdir()
    artifacts = store(tmp_path)
    verifier = HmacArtifactVerifier()

    async def check() -> None:
        session = WorkspaceSession(source_root)
        async with (
            Sandbox(
                SandboxConfiguration(
                    backend=FakeBackend(session),
                    artifact_store=artifacts,
                    trusted_artifact_verifiers={verifier.key_id: verifier},
                    require_signed_artifacts=True,
                    staging_directory=tmp_path / "staging",
                )
            ) as sandbox,
            await sandbox.create(SandboxCreateRequest(policy=workspace_policy())) as instance,
        ):
            with pytest.raises(SandboxArtifactError, match="no artifact signer"):
                await instance.snapshot(SnapshotRequest("runs/required"))
        assert not await artifacts.exists(ArtifactExistenceRequest("runs/required"))

    (tmp_path / "staging").mkdir()
    asyncio.run(check())


def test_snapshot_refuses_active_executions_and_missing_workspace_policy(tmp_path: Path) -> None:
    artifacts = store(tmp_path)

    async def check() -> None:
        session = WorkspaceSession(tmp_path)
        async with owner(FakeBackend(session), artifacts, tmp_path) as sandbox:
            async with await sandbox.create(
                SandboxCreateRequest(policy=workspace_policy())
            ) as instance:
                handle = await instance.start(make_request("import time; time.sleep(30)"))
                await session.started.wait()
                with pytest.raises(SandboxStateError, match="no active"):
                    await instance.snapshot(SnapshotRequest("busy"))
                await handle.cancel(CancellationRequest(force=True))
            with pytest.raises(SandboxCapabilityError, match="workspace=True"):
                await sandbox.create(SandboxCreateRequest(workspace_snapshot="missing"))
        assert not await artifacts.exists(ArtifactExistenceRequest("busy"))
        assert list((tmp_path / "staging").iterdir()) == []

    asyncio.run(check())


def test_artifact_operations_fail_closed_without_a_store(tmp_path: Path) -> None:
    async def check() -> None:
        session = WorkspaceSession(tmp_path)
        async with Sandbox(SandboxConfiguration(backend=FakeBackend(session))) as sandbox:
            with pytest.raises(SandboxCapabilityError, match="artifact_store"):
                await sandbox.create(
                    SandboxCreateRequest(policy=workspace_policy(), workspace_snapshot="base")
                )
            async with await sandbox.create(
                SandboxCreateRequest(policy=workspace_policy())
            ) as instance:
                with pytest.raises(SandboxCapabilityError, match="artifact_store"):
                    await instance.snapshot(SnapshotRequest("base"))
        assert session.closed == 1

    asyncio.run(check())


@pytest.mark.parametrize("key", ["", "../escape", "/absolute", "a//b", "x.manifest.json"])
def test_invalid_artifact_keys_are_rejected_before_preparing(key: str, tmp_path: Path) -> None:
    async def check() -> None:
        backend = FakeBackend(WorkspaceSession(tmp_path))
        async with owner(backend, store(tmp_path), tmp_path) as sandbox:
            with pytest.raises(ValueError, match="key"):
                await sandbox.create(
                    SandboxCreateRequest(policy=workspace_policy(), workspace_snapshot=key)
                )
        assert not backend.preparing.is_set()

    asyncio.run(check())


def test_restore_rejects_tampered_or_mismatched_artifacts(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    (root / "file").write_text("value")
    artifacts = store(tmp_path)
    archive = artifacts.root / "snapshot"
    manifest_file = artifacts.root / "snapshot.manifest.json"

    async def check() -> None:
        async with (
            owner(FakeBackend(WorkspaceSession(root)), artifacts, tmp_path) as sandbox,
            await sandbox.create(SandboxCreateRequest(policy=workspace_policy())) as instance,
        ):
            await instance.snapshot(SnapshotRequest("snapshot"))

        async def restore(session: WorkspaceSession) -> None:
            async with owner(FakeBackend(session), artifacts, tmp_path) as sandbox:
                await sandbox.create(
                    SandboxCreateRequest(policy=workspace_policy(), workspace_snapshot="snapshot")
                )

        original = manifest_file.read_text()
        session = WorkspaceSession(tmp_path / "unused")
        record = json.loads(original)
        record["backend"] = "other"
        manifest_file.write_text(json.dumps(record))
        with pytest.raises(SandboxArtifactError, match="backend"):
            await restore(session)
        assert session.closed == 1
        record = json.loads(original)
        record["kind"] = ArtifactKind.EXECUTION_CHECKPOINT.value
        manifest_file.write_text(json.dumps(record))
        with pytest.raises(SandboxArtifactError, match="execution-checkpoint"):
            await restore(WorkspaceSession(tmp_path / "unused"))
        record = json.loads(original)
        record["archive"] = "other"
        manifest_file.write_text(json.dumps(record))
        with pytest.raises(SandboxArtifactError, match="different key"):
            await restore(WorkspaceSession(tmp_path / "unused"))
        manifest_file.write_text('{"kind": "workspace-snapshot"}')
        with pytest.raises(SandboxArtifactError, match="malformed"):
            await restore(WorkspaceSession(tmp_path / "unused"))
        manifest_file.write_text(original)
        with archive.open("r+b") as file:
            file.seek(600)
            file.write(b"X")
        with pytest.raises(SandboxArtifactError, match="integrity"):
            await restore(WorkspaceSession(tmp_path / "unused"))
        manifest_file.unlink()
        with pytest.raises(SandboxArtifactError, match="does not exist"):
            await restore(WorkspaceSession(tmp_path / "unused"))
        assert list((tmp_path / "staging").iterdir()) == []

    asyncio.run(check())


def _tar_with(member: tarfile.TarInfo, data: bytes = b"") -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as bundle:
        member.size = len(data) if member.isreg() else 0
        bundle.addfile(member, io.BytesIO(data) if member.isreg() else None)
    return buffer.getvalue()


@pytest.mark.parametrize(
    "member",
    [
        tarfile.TarInfo("/absolute"),
        tarfile.TarInfo("../escape"),
        tarfile.TarInfo("a/../../escape"),
    ],
)
def test_workspace_validation_rejects_escaping_names(
    member: tarfile.TarInfo, tmp_path: Path
) -> None:
    archive = tmp_path / "unsafe.tar"
    archive.write_bytes(_tar_with(member, b"x"))
    with pytest.raises(SandboxArtifactError, match="unsafe"):
        asyncio.run(_artifacts.validate_workspace_tar(archive, max_members=10, max_bytes=10))


@pytest.mark.parametrize(
    ("kind", "target", "message"),
    [
        (tarfile.SYMTYPE, "/etc/passwd", "unsafe"),
        (tarfile.SYMTYPE, "../../outside", "unsafe"),
        (tarfile.LNKTYPE, "../outside", "unsafe"),
        (tarfile.CHRTYPE, "", "not a regular"),
        (tarfile.FIFOTYPE, "", "not a regular"),
    ],
)
def test_workspace_validation_rejects_links_and_special_files(
    kind: bytes, target: str, message: str, tmp_path: Path
) -> None:
    member = tarfile.TarInfo("entry")
    member.type = kind
    member.linkname = target
    archive = tmp_path / "unsafe.tar"
    archive.write_bytes(_tar_with(member))
    with pytest.raises(SandboxArtifactError, match=message):
        asyncio.run(_artifacts.validate_workspace_tar(archive, max_members=10, max_bytes=10))


def test_workspace_validation_bounds_members_size_and_format(tmp_path: Path) -> None:
    archive = tmp_path / "big.tar"
    archive.write_bytes(_tar_with(tarfile.TarInfo("file"), b"0123456789"))
    with pytest.raises(SandboxArtifactError, match="size limit"):
        asyncio.run(_artifacts.validate_workspace_tar(archive, max_members=10, max_bytes=9))
    with pytest.raises(SandboxArtifactError, match="too many"):
        asyncio.run(_artifacts.validate_workspace_tar(archive, max_members=0, max_bytes=100))
    archive.write_bytes(b"not a tar archive" * 64)
    with pytest.raises(SandboxArtifactError, match="valid uncompressed tar"):
        asyncio.run(_artifacts.validate_workspace_tar(archive, max_members=10, max_bytes=100))


_SEGMENT = st.sampled_from(["a", "b", "..", ".", "", "c d", "é"])


@settings(
    max_examples=150, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture]
)
@given(parts=st.lists(_SEGMENT, min_size=1, max_size=5), absolute=st.booleans())
def test_workspace_validation_never_accepts_a_name_outside_the_root(
    parts: list[str], absolute: bool, tmp_path: Path
) -> None:
    name = ("/" if absolute else "") + "/".join(parts)
    if not name.strip("/"):
        return
    archive = tmp_path / "generated.tar"
    archive.write_bytes(_tar_with(tarfile.TarInfo(name), b"x"))
    try:
        asyncio.run(_artifacts.validate_workspace_tar(archive, max_members=10, max_bytes=10))
    except SandboxArtifactError:
        return
    root = Path("/isolattice-workspace")
    resolved = (root / name.lstrip("/")).resolve() if not absolute else None
    assert not absolute
    assert resolved is not None
    assert resolved.is_relative_to(root.resolve())


def test_session_close_runs_once_and_failures_surface(tmp_path: Path) -> None:
    async def check() -> None:
        session = WorkspaceSession(tmp_path)
        sandbox = Sandbox(SandboxConfiguration(backend=FakeBackend(session)))
        instance = await sandbox.create(SandboxCreateRequest())
        await instance.stop()
        await instance.stop()
        await sandbox.close()
        assert session.closed == 1

        failing = WorkspaceSession(tmp_path)
        failing.fail_close = True
        other = Sandbox(SandboxConfiguration(backend=FakeBackend(failing)))
        instance = await other.create(SandboxCreateRequest())
        with pytest.raises(BaseExceptionGroup) as raised:
            await instance.stop()
        assert any("injected session close" in str(item) for item in raised.value.exceptions)
        with pytest.raises(BaseExceptionGroup):
            await other.close()
        assert failing.closed == 2
        failing.fail_close = False
        await other.close()
        assert failing.closed == 3

    asyncio.run(check())


def test_failed_workspace_import_closes_the_prepared_session(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    artifacts = store(tmp_path)

    async def check() -> None:
        async with (
            owner(FakeBackend(WorkspaceSession(root)), artifacts, tmp_path) as sandbox,
            await sandbox.create(SandboxCreateRequest(policy=workspace_policy())) as instance,
        ):
            await instance.snapshot(SnapshotRequest("snapshot"))
        session = WorkspaceSession(tmp_path / "unused")
        session.fail_import = True
        async with owner(FakeBackend(session), artifacts, tmp_path) as sandbox:
            with pytest.raises(RuntimeError, match="injected import"):
                await sandbox.create(
                    SandboxCreateRequest(policy=workspace_policy(), workspace_snapshot="snapshot")
                )
        assert session.closed == 1
        assert list((tmp_path / "staging").iterdir()) == []

    asyncio.run(check())


def test_checkpoint_and_restore_wiring(tmp_path: Path) -> None:
    artifacts = store(tmp_path)

    async def check() -> None:
        session = WorkspaceSession(tmp_path)
        async with (
            owner(FakeBackend(session), artifacts, tmp_path) as sandbox,
            await sandbox.create(SandboxCreateRequest()) as instance,
        ):
            handle = await instance.start(make_request("import time; time.sleep(30)"))
            with pytest.raises(SandboxStateError, match="running"):
                await handle.checkpoint(CheckpointRequest("early"))
            await session.started.wait()
            manifest = await handle.checkpoint(CheckpointRequest("run"))
            assert manifest.kind is ArtifactKind.EXECUTION_CHECKPOINT
            assert manifest.format == "backend-checkpoint"
            await handle.cancel(CancellationRequest(force=True))
            with pytest.raises(SandboxStateError, match="running"):
                await handle.checkpoint(CheckpointRequest("late"))
            with pytest.raises(SandboxArtifactError, match="does not exist"):
                await instance.restore(CheckpointRestoreRequest("missing"))
            restored = await instance.restore(CheckpointRestoreRequest("run"))
            await session.restored_event.wait()
            assert session.restored == [b"checkpoint:" + handle.execution_id.encode()]
            await restored.cancel(CancellationRequest(force=True))
            with pytest.raises(TypeError, match="keep_connections"):
                await instance.restore(CheckpointRestoreRequest("run", keep_connections=1))  # pyrefly: ignore[bad-argument-type]
            session.restored_event.clear()
            kept = await instance.restore(CheckpointRestoreRequest("run", keep_connections=True))
            await session.restored_event.wait()
            assert session.kept_connections == [False, True]
            await kept.cancel(CancellationRequest(force=True))
        assert list((tmp_path / "staging").iterdir()) == []

    asyncio.run(check())


def test_restore_and_staging_cleanup_failures_are_both_preserved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class FailedRestore(WorkspaceSession):
        @override
        async def restore_boundary(self, restore: BoundaryRestoreRequest, /) -> Boundary:
            raise SandboxBackendError("injected restore failure")

    artifacts = store(tmp_path)

    async def check() -> None:
        session = FailedRestore(tmp_path)
        async with (
            owner(FakeBackend(session), artifacts, tmp_path) as sandbox,
            await sandbox.create(SandboxCreateRequest()) as instance,
        ):
            handle = await instance.start(make_request("import time; time.sleep(30)"))
            await session.started.wait()
            await handle.checkpoint(CheckpointRequest("checkpoint"))
            await handle.cancel(CancellationRequest(force=True))

            original_unstage = _artifacts.unstage
            fail_once = True

            async def fail_cleanup(path: Path) -> None:
                nonlocal fail_once
                if fail_once:
                    fail_once = False
                    raise OSError("injected restore staging failure")
                await original_unstage(path)

            monkeypatch.setattr(_artifacts, "unstage", fail_cleanup)
            restored = await instance.restore(CheckpointRestoreRequest("checkpoint"))
            with pytest.raises(ExceptionGroup) as caught:
                await restored.wait()
            errors = exceptions(caught.value)
            assert any(isinstance(error, SandboxBackendError) for error in errors)
            assert any(isinstance(error, OSError) for error in errors)
        assert list((tmp_path / "staging").iterdir()) == []

    asyncio.run(check())


def test_cancelled_restore_keeps_staging_worker_owned(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    artifacts = store(tmp_path)
    started = threading.Event()
    release = threading.Event()
    original_unstage = _artifacts.unstage
    calls = 0

    async def gated_unstage(path: Path) -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            started.set()
            await asyncio.to_thread(release.wait)
        await original_unstage(path)

    async def check() -> None:
        session = WorkspaceSession(tmp_path)
        policy = SandboxPolicy(termination=TerminationPolicy(cleanup_deadline=0.1))
        async with (
            owner(FakeBackend(session), artifacts, tmp_path) as sandbox,
            await sandbox.create(SandboxCreateRequest(policy=policy)) as instance,
        ):
            handle = await instance.start(make_request("import time; time.sleep(30)"))
            await session.started.wait()
            await handle.checkpoint(CheckpointRequest("checkpoint"))
            await handle.cancel(CancellationRequest(force=True))
            monkeypatch.setattr(_artifacts, "unstage", gated_unstage)
            restored = await instance.restore(CheckpointRestoreRequest("checkpoint"))
            try:
                assert await asyncio.to_thread(started.wait, 2)
                with pytest.raises(TerminationVerificationError):
                    await restored.cancel(CancellationRequest(force=True))
                assert calls == 1
                assert instance.pending_late_cleanups == 1
                assert list((tmp_path / "staging").iterdir())
                assert session.closed == 0
            finally:
                release.set()
                for task in tuple(instance._late_cleanups):
                    await asyncio.wait_for(asyncio.shield(task), 5)
        assert list((tmp_path / "staging").iterdir()) == []

    asyncio.run(check())


def test_instance_close_waits_for_inflight_checkpoint(tmp_path: Path) -> None:
    class GatedSession(WorkspaceSession):
        def __init__(self) -> None:
            super().__init__(tmp_path)
            self.checkpoint_started = asyncio.Event()
            self.finish_checkpoint = asyncio.Event()

        @override
        async def checkpoint(self, checkpoint: BoundaryCheckpointRequest, /) -> None:
            boundary = checkpoint.boundary
            destination = checkpoint.destination
            leave_running = checkpoint.leave_running
            self.checkpoint_started.set()
            await self.finish_checkpoint.wait()
            await super().checkpoint(
                BoundaryCheckpointRequest(boundary, destination, leave_running=leave_running)
            )

    async def check() -> None:
        session = GatedSession()
        async with owner(FakeBackend(session), store(tmp_path), tmp_path) as sandbox:
            instance = await sandbox.create(SandboxCreateRequest())
            handle = await instance.start(make_request("import time; time.sleep(30)"))
            await session.started.wait()
            checkpoint = asyncio.create_task(handle.checkpoint(CheckpointRequest("checkpoint")))
            await asyncio.wait_for(session.checkpoint_started.wait(), 2)
            closing = asyncio.create_task(instance.close())
            try:
                with pytest.raises(TimeoutError):
                    await asyncio.wait_for(asyncio.shield(closing), 0.1)
                assert session.closed == 0
                session.finish_checkpoint.set()
                await checkpoint
                await closing
                assert session.closed == 1
                assert list((tmp_path / "staging").iterdir()) == []
            finally:
                session.finish_checkpoint.set()
                await asyncio.gather(checkpoint, closing, return_exceptions=True)

    asyncio.run(check())


@pytest.mark.parametrize("cancel", [False, True])
def test_instance_close_waits_for_inflight_restore(tmp_path: Path, cancel: bool) -> None:
    class GatedStore(LocalArtifactStore):
        def __init__(self, root: Path) -> None:
            super().__init__(LocalArtifactStoreConfiguration(root))
            self.fetch_started = asyncio.Event()
            self.finish_fetch = asyncio.Event()

        @override
        async def fetch(self, retrieval: ArtifactFetch, /) -> ArtifactManifest:
            key = retrieval.key
            destination = retrieval.destination
            max_bytes = retrieval.max_bytes
            self.fetch_started.set()
            await self.finish_fetch.wait()
            return await super().fetch(ArtifactFetch(key, destination, max_bytes=max_bytes))

    async def check() -> None:
        root = tmp_path / "store"
        root.mkdir()
        artifacts = GatedStore(root)
        session = WorkspaceSession(tmp_path)
        async with owner(FakeBackend(session), artifacts, tmp_path) as sandbox:
            instance = await sandbox.create(SandboxCreateRequest())
            handle = await instance.start(make_request("import time; time.sleep(30)"))
            await session.started.wait()
            await handle.checkpoint(CheckpointRequest("checkpoint"))
            await handle.cancel(CancellationRequest(force=True))
            restoring = asyncio.create_task(
                instance.restore(CheckpointRestoreRequest("checkpoint"))
            )
            await asyncio.wait_for(artifacts.fetch_started.wait(), 2)
            if cancel:
                restoring.cancel()
                await asyncio.sleep(0)
            closing = asyncio.create_task(instance.close())
            try:
                with pytest.raises(TimeoutError):
                    await asyncio.wait_for(asyncio.shield(closing), 0.1)
                assert session.closed == 0
                artifacts.finish_fetch.set()
                if cancel:
                    with pytest.raises(asyncio.CancelledError):
                        await restoring
                else:
                    with pytest.raises(SandboxStateError, match="not accepting"):
                        await restoring
                await closing
                assert session.closed == 1
                assert session.restored == []
                assert list((tmp_path / "staging").iterdir()) == []
            finally:
                artifacts.finish_fetch.set()
                await asyncio.gather(restoring, closing, return_exceptions=True)

    asyncio.run(check())


@pytest.mark.parametrize("corruption", ["flipped", "truncated", "extended", "kind", "manifest"])
def test_corrupted_checkpoint_is_never_restored(tmp_path: Path, corruption: str) -> None:
    artifacts = store(tmp_path)
    archive = artifacts.root / "run"
    manifest_file = artifacts.root / "run.manifest.json"

    async def check() -> None:
        session = WorkspaceSession(tmp_path)
        async with (
            owner(FakeBackend(session), artifacts, tmp_path) as sandbox,
            await sandbox.create(SandboxCreateRequest()) as instance,
        ):
            handle = await instance.start(make_request("import time; time.sleep(30)"))
            await session.started.wait()
            await handle.checkpoint(CheckpointRequest("run"))
            await handle.cancel(CancellationRequest(force=True))
            data = archive.read_bytes()
            if corruption == "flipped":
                archive.write_bytes(bytes([data[0] ^ 0xFF]) + data[1:])
            elif corruption == "truncated":
                archive.write_bytes(data[:-1])
            elif corruption == "extended":
                archive.write_bytes(data + bytes(1))
            elif corruption == "kind":
                record = json.loads(manifest_file.read_text())
                record["kind"] = ArtifactKind.WORKSPACE_SNAPSHOT.value
                manifest_file.write_text(json.dumps(record))
            else:
                manifest_file.write_text("{not json")
            with pytest.raises(SandboxArtifactError):
                await instance.restore(CheckpointRestoreRequest("run"))
            assert session.restored == []
        assert list((tmp_path / "staging").iterdir()) == []

    asyncio.run(check())


def test_unsupported_checkpoint_leaves_no_partial_files(tmp_path: Path) -> None:
    artifacts = store(tmp_path)

    async def check() -> None:
        session = FakeSession()
        async with (
            owner(FakeBackend(session), artifacts, tmp_path) as sandbox,
            await sandbox.create(SandboxCreateRequest()) as instance,
        ):
            handle = await instance.start(make_request("import time; time.sleep(30)"))
            await session.started.wait()
            with pytest.raises(SandboxCapabilityError, match="checkpoints"):
                await handle.checkpoint(CheckpointRequest("run"))
            await handle.cancel(CancellationRequest(force=True))
        assert list(artifacts.root.iterdir()) == []
        assert list((tmp_path / "staging").iterdir()) == []

    asyncio.run(check())


def test_restore_argv_is_internal_and_valid() -> None:
    assert (
        ExecutionRequest(argv=("isolattice-restored-checkpoint",)).argv[0].startswith("isolattice")
    )
