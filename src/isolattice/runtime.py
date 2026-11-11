"""Async sandbox ownership and bounded execution."""

from __future__ import annotations

import asyncio
import logging
import os
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Literal, NoReturn, Self

from . import _artifacts
from ._async import (
    discard_remaining,
    raise_combined,
    raise_with_cleanup,
    reap_attach,
    root_exit,
    settle,
    wait_until,
)
from .backend import Backend, BackendSession, Boundary
from .configuration import PolicyValidator, run_validators
from .errors import (
    SandboxArtifactError,
    SandboxBackendError,
    SandboxCapabilityError,
    SandboxExecutionError,
    SandboxQuotaError,
    SandboxStateError,
    SandboxTimeoutError,
    TerminationVerificationError,
)
from .events import EventKind, EventSink, LoggingEventSink, SandboxEvent
from .models import (
    PROXY_ENVIRONMENT,
    ArtifactKind,
    ArtifactManifest,
    ArtifactSignature,
    BackendReport,
    Capability,
    ExecutionRequest,
    ExecutionResult,
    OutputChunk,
    ResourceUsage,
    SandboxPolicy,
    TerminationReport,
    validate_artifact_key,
)
from .observability import InstanceDiagnostics, SandboxDiagnostics, SandboxHealth
from .quotas import ResourceClaim, ResourceController, validate_tenant
from .resolution import unmet_preferences
from .storage import ArtifactSigner, ArtifactStore, ArtifactVerifier

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Awaitable, Callable
    from types import TracebackType

__all__ = ["ExecutionHandle", "Sandbox", "SandboxInstance"]

_CHUNK_SIZE = 65536
_DRAIN_TIMEOUT = 5.0
_MAX_ARTIFACT_BYTES = 16 * 1024**3
_MAX_ARCHIVE_MEMBERS = 1_000_000
_RESTORED_ARGV = "isolattice-restored-checkpoint"
_SCAN_CHUNK = 1024 * 1024
_MAX_ARTIFACT_SECRETS = 64
_MIN_SECRET_BYTES = 4
_MAX_SECRET_BYTES = 4096
_logger = logging.getLogger("isolattice")


def _contains_uncertain_termination(error: BaseException) -> bool:
    if isinstance(error, TerminationVerificationError):
        return True
    if isinstance(error, BaseExceptionGroup):
        return any(_contains_uncertain_termination(child) for child in error.exceptions)
    return False


def _sole_error(grouped: BaseExceptionGroup[BaseException]) -> BaseException:
    # A task group wraps even a single failure; callers expect the typed error itself.
    error: BaseException = grouped
    while isinstance(error, BaseExceptionGroup) and len(error.exceptions) == 1:
        error = error.exceptions[0]
    return error


def _require_enabled(policy: SandboxPolicy, capability: Capability, action: str) -> None:
    if capability in policy.disabled_capabilities:
        raise SandboxCapabilityError(
            f"{action} is refused because the policy disables {capability.value}"
        )


def _contains_secret(archive: Path, secrets: tuple[bytes, ...]) -> bool:
    """Stream ``archive`` and report whether any secret appears in its raw bytes."""
    overlap = max(len(secret) for secret in secrets) - 1
    tail = b""
    with archive.open("rb") as file:
        while chunk := file.read(_SCAN_CHUNK):
            window = tail + chunk
            if any(secret in window for secret in secrets):
                return True
            tail = window[-overlap:] if overlap else b""
    return False


def _capture(buffer: bytearray, data: bytes, limit: int) -> bool:
    remaining = max(0, limit - len(buffer))
    buffer.extend(data[:remaining])
    return len(data) > remaining


async def _publish(
    owner: Sandbox,
    session: BackendSession,
    sandbox_id: str,
    execution_id: str | None,
    kind: ArtifactKind,
    archive_format: str,
    key: str,
    produce: Callable[[Path], Awaitable[None]],
) -> ArtifactManifest:
    store = owner._require_store()
    validate_artifact_key(key)
    if owner._require_signed_artifacts and owner._artifact_signer is None:
        raise SandboxArtifactError(
            "signed artifacts are required but no artifact signer is configured"
        )
    if await store.exists(key):
        raise SandboxArtifactError(f"artifact {key!r} already exists")
    staging = await _artifacts.stage(owner._staging_directory)
    try:
        archive = staging / "archive"
        await produce(archive)
        secrets = owner._artifact_secrets
        if secrets and await asyncio.to_thread(_contains_secret, archive, secrets):
            raise SandboxArtifactError(
                "the artifact contains a configured secret and was not published"
            )
        # Only process state depends on the capturing engine; file archives are portable.
        environment = (
            await session.artifact_environment()
            if kind is ArtifactKind.EXECUTION_CHECKPOINT
            else {}
        )
        manifest = await _artifacts.seal(kind, session.backend_name, archive_format, archive, key)
        if environment:
            manifest = replace(manifest, metadata=environment)
        if owner._artifact_signer is not None:
            signer = owner._artifact_signer
            algorithm = signer.algorithm
            key_id = signer.key_id
            signature = await signer.sign(manifest.signing_payload())
            manifest = replace(
                manifest,
                signature=ArtifactSignature(algorithm, key_id, signature),
            )
        await store.publish(key, archive, manifest)
    except BaseException as error:
        cleanup = await settle(asyncio.create_task(_artifacts.unstage(staging)))
        raise_with_cleanup(
            "artifact publication and staging cleanup failed",
            error,
            cleanup.error,
            cleanup.interrupted,
        )
    cleanup = await settle(asyncio.create_task(_artifacts.unstage(staging)))
    raise_combined("artifact staging cleanup failed", cleanup.error, cleanup.interrupted)
    owner._emit(
        EventKind.ARTIFACT_PUBLISHED,
        sandbox_id,
        session.backend_name,
        execution_id,
        key=key,
        artifact_kind=kind.value,
        size=manifest.size,
    )
    return manifest


async def _fetch(
    owner: Sandbox,
    session: BackendSession,
    sandbox_id: str,
    key: str,
    kind: ArtifactKind,
    archive_format: str,
    validate: Callable[[Path], Awaitable[None]] | None,
) -> tuple[Path, Path]:
    store = owner._require_store()
    validate_artifact_key(key)
    staging = await _artifacts.stage(owner._staging_directory)
    try:
        archive = staging / "archive"
        manifest = await store.fetch(key, archive, max_bytes=_MAX_ARTIFACT_BYTES)
        if not isinstance(manifest, ArtifactManifest):
            raise SandboxArtifactError("artifact store returned no ArtifactManifest")
        signature = manifest.signature
        if signature is None:
            if owner._require_signed_artifacts:
                raise SandboxArtifactError("artifact manifest is unsigned")
        else:
            verifier = owner._trusted_artifact_verifiers.get(signature.key_id)
            if verifier is None:
                raise SandboxArtifactError(
                    f"artifact signature key {signature.key_id!r} is not trusted"
                )
            if verifier.algorithm != signature.algorithm:
                raise SandboxArtifactError(
                    f"artifact signature algorithm {signature.algorithm!r} is not trusted"
                )
            try:
                valid = await verifier.verify(manifest.signing_payload(), signature.value)
            except Exception as error:
                raise SandboxArtifactError("artifact signature verification failed") from error
            if not isinstance(valid, bool):
                raise SandboxArtifactError("artifact verifier returned a non-boolean result")
            if not valid:
                raise SandboxArtifactError("artifact manifest signature is invalid")
        await _artifacts.verify(
            archive,
            manifest,
            key=key,
            kind=kind,
            backend=session.backend_name,
            archive_format=archive_format,
            max_bytes=_MAX_ARTIFACT_BYTES,
        )
        if kind is ArtifactKind.EXECUTION_CHECKPOINT:
            await session.check_restore_environment(manifest.metadata)
        if validate is not None:
            await validate(archive)
    except BaseException as error:
        cleanup = await settle(asyncio.create_task(_artifacts.unstage(staging)))
        raise_with_cleanup(
            "artifact fetch and staging cleanup failed",
            error,
            cleanup.error,
            cleanup.interrupted,
        )
    owner._emit(
        EventKind.ARTIFACT_RESTORED,
        sandbox_id,
        session.backend_name,
        None,
        key=key,
        artifact_kind=kind.value,
        size=manifest.size,
    )
    return staging, archive


async def _validate_workspace(archive: Path) -> None:
    await _artifacts.validate_workspace_tar(
        archive, max_members=_MAX_ARCHIVE_MEMBERS, max_bytes=_MAX_ARTIFACT_BYTES
    )


async def _validate_rootfs(archive: Path) -> None:
    await _artifacts.validate_rootfs_tar(
        archive, max_members=_MAX_ARCHIVE_MEMBERS, max_bytes=_MAX_ARTIFACT_BYTES
    )


class ExecutionHandle:
    """One execution and its single backpressured output subscription."""

    def __init__(
        self,
        instance: SandboxInstance,
        session: BackendSession,
        request: ExecutionRequest,
        execution_id: str,
        *,
        restore_source: Path | None = None,
        staging: Path | None = None,
        keep_connections: bool = False,
    ) -> None:
        self._instance = instance
        self._session = session
        self._request = request
        self._restore_source = restore_source
        self._keep_connections = keep_connections
        self._staging = staging
        self.execution_id = execution_id
        self._boundary: Boundary | None = None
        self._process: asyncio.subprocess.Process | None = None
        self._force_requested = asyncio.Event()
        self._queue: asyncio.Queue[OutputChunk] = asyncio.Queue(instance.policy.output_queue_chunks)
        self._output_done = asyncio.Event()
        self._stream_claimed = False
        self._cancel_requested = False
        self._artifact_lock = asyncio.Lock()
        self._paused = False
        self._moving = False
        self._observed = False
        self._stdout = bytearray()
        self._stderr = bytearray()
        self._stdout_truncated = False
        self._stderr_truncated = False
        self._termination: TerminationReport | None = None
        self._work: asyncio.Task[int] | None = None
        self._cleanup_deadline: float | None = None
        self._stop_requested = asyncio.Event()
        self._launched = asyncio.Event()
        self._task = asyncio.create_task(self._run(), name=f"isolattice-execution-{execution_id}")
        self._task.add_done_callback(lambda _: instance._execution_done(self))

    def _register_boundary(self, boundary: Boundary) -> None:
        if self._boundary is not None and self._boundary is not boundary:
            raise SandboxBackendError("backend attempted to replace an owned execution boundary")
        self._boundary = boundary

    def _begin_deadline(self) -> float:
        if self._cleanup_deadline is None:
            self._cleanup_deadline = (
                asyncio.get_running_loop().time()
                + self._instance.policy.termination.cleanup_deadline
            )
        return self._cleanup_deadline

    def _request_stop(self, *, force: bool = False) -> None:
        if force:
            self._force_requested.set()
        if not self._task.done() and not self._cancel_requested:
            self._cancel_requested = True
            self._begin_deadline()
            self._stop_requested.set()
            if self._work is not None:
                self._work.cancel()

    def _deadline_exceeded(self, phase: str) -> TerminationVerificationError:
        boundary = self._boundary
        notes = [
            f"cleanup deadline of {self._instance.policy.termination.cleanup_deadline}s "
            f"was exceeded while {phase}",
            "remaining cleanup continues in the background, owned by the sandbox instance",
        ]
        if boundary is not None:
            notes.append(f"reconcile backend resource {boundary.name!r} if it persists")
        report = TerminationReport(
            boundary.boundary_id if boundary is not None else self.execution_id,
            0,
            0,
            "unknown",
            False,
            tuple(notes),
        )
        return TerminationVerificationError(
            "cleanup exceeded its hard deadline; boundary state is unknown", report
        )

    async def _late_cleanup(self, work: asyncio.Task[int]) -> TerminationReport | None:
        await asyncio.gather(work, return_exceptions=True)
        return await self._cleanup()

    def _mark_observed(self) -> None:
        self._observed = True
        self._instance._unobserved.pop(self, None)

    async def _release_staging(self) -> None:
        # Concurrent cancel and close both remove the tree; removal tolerates that.
        if self._staging is not None:
            await _artifacts.unstage(self._staging)
            self._staging = None

    async def _allocate(self) -> Boundary:
        if self._restore_source is not None:
            try:
                # The keyword is passed only when requested, so sessions written before
                # it existed keep working for ordinary restores.
                if self._keep_connections:
                    return await self._session.restore_boundary(
                        self._restore_source,
                        self._instance.sandbox_id,
                        self.execution_id,
                        self._register_boundary,
                        keep_connections=True,
                    )
                return await self._session.restore_boundary(
                    self._restore_source,
                    self._instance.sandbox_id,
                    self.execution_id,
                    self._register_boundary,
                )
            finally:
                # The checkpoint holds workload memory; drop it once it is restored.
                await self._release_staging()
        return await self._session.create_boundary(
            self._request,
            self._instance.sandbox_id,
            self.execution_id,
            self._register_boundary,
        )

    def _running_boundary(self, action: str) -> Boundary:
        boundary = self._boundary
        if boundary is None or self._process is None or self._task.done() or self._cancel_requested:
            raise SandboxStateError(f"only a running execution can be {action}")
        return boundary

    def _require_unpaused(self, action: str) -> None:
        if self._paused:
            raise SandboxStateError(f"resume the paused execution before {action} it")

    @property
    def paused(self) -> bool:
        """Whether :meth:`pause` took effect and no later :meth:`resume` has succeeded."""
        return self._paused

    @property
    def state(self) -> Literal["starting", "running", "paused", "cleaning_up", "finished"]:
        """The execution's lifecycle state.

        ``starting`` covers boundary allocation and backend start, ``running`` begins
        once the workload was launched, ``cleaning_up`` once the workload ended or
        was stopped and ``finished`` once termination was verified or failed.
        """
        if self._task.done():
            return "finished"
        if self._cleanup_deadline is not None or self._cancel_requested:
            return "cleaning_up"
        if self._paused:
            return "paused"
        return "running" if self._launched.is_set() else "starting"

    @property
    def boundary_id(self) -> str | None:
        """The backend's immutable identity of this execution's boundary, once allocated."""
        return None if self._boundary is None else self._boundary.boundary_id

    @property
    def boundary_name(self) -> str | None:
        """The backend resource name used in reconciliation notes, once allocated."""
        return None if self._boundary is None else self._boundary.name

    async def started(self) -> None:
        """Wait until the workload was launched inside its verified boundary.

        Raises:
            SandboxStateError: The execution ended before its workload started;
                :meth:`wait` reports why.
        """
        launched = asyncio.create_task(self._launched.wait())
        try:
            await asyncio.wait((launched, self._task), return_when=asyncio.FIRST_COMPLETED)
        finally:
            launched.cancel()
            await asyncio.gather(launched, return_exceptions=True)
        if not self._launched.is_set():
            raise SandboxStateError("the execution ended before its workload started")

    async def usage(self) -> ResourceUsage:
        """Read the current resource usage of this running execution's boundary.

        Raises:
            SandboxStateError: The execution is not running.
            SandboxCapabilityError: The backend cannot report resource usage.
        """
        boundary = self._running_boundary("observed")
        usage = await self._session.boundary_usage(boundary)
        if not isinstance(usage, ResourceUsage):
            raise SandboxBackendError("backend returned no ResourceUsage")
        return usage

    async def pause(self) -> None:
        """Freeze every process of this running execution until :meth:`resume`.

        The execution timeout keeps counting while the execution is paused. Stopping
        or cancelling a paused execution terminates it; backends resume it first so
        graceful termination can run.

        Raises:
            SandboxStateError: The execution is not running or is already paused.
            SandboxCapabilityError: The backend does not support pausing.
        """
        _require_enabled(self._instance.policy, Capability.PAUSE, "pausing")
        async with self._artifact_lock:
            boundary = self._running_boundary("paused")
            if self._paused:
                raise SandboxStateError("the execution is already paused")
            await self._session.pause_boundary(boundary)
            self._paused = True
        self._instance._emit(EventKind.EXECUTION_PAUSED, self.execution_id)

    async def resume(self) -> None:
        """Resume an execution frozen by :meth:`pause`.

        If resuming fails, :attr:`paused` stays true and the call can be retried.

        Raises:
            SandboxStateError: The execution is not paused or no longer running.
        """
        async with self._artifact_lock:
            if not self._paused:
                raise SandboxStateError("only a paused execution can be resumed")
            boundary = self._running_boundary("resumed")
            await self._session.resume_boundary(boundary)
            self._paused = False
        self._instance._emit(EventKind.EXECUTION_RESUMED, self.execution_id)

    async def checkpoint(self, key: str, *, leave_running: bool = True) -> ArtifactManifest:
        """Checkpoint the running workload into the artifact store.

        The archive contains workload memory and must be protected like the workload.

        Args:
            key: A new artifact key; see :func:`isolattice.validate_artifact_key`.
            leave_running: With ``False`` the workload is stopped as part of the
                checkpoint, so restoring it elsewhere moves it rather than copying
                it. This execution then ends as cancelled; :meth:`cancel` returns
                its verified termination report. If the checkpoint fails after the
                backend stopped the workload, the execution also ends as cancelled.

        Returns:
            The integrity manifest published with the checkpoint.
        """
        if not isinstance(leave_running, bool):
            raise TypeError("leave_running must be a bool")
        _require_enabled(self._instance.policy, Capability.CHECKPOINTS, "checkpointing")

        async def produce(archive: Path) -> None:
            if leave_running:
                await self._session.checkpoint(boundary, archive)
                return
            # Set first: once the backend stops the workload, its exit is not a result.
            self._moving = True
            try:
                await self._session.checkpoint(boundary, archive, leave_running=False)
            except BaseException:
                if not self._task.done() and self._work is not None and not self._work.done():
                    self._moving = False
                raise
            self._request_stop()

        async with self._artifact_lock:
            boundary = self._running_boundary("checkpointed")
            self._require_unpaused("checkpointing")
            return await _publish(
                self._instance._owner,
                self._session,
                self._instance.sandbox_id,
                self.execution_id,
                ArtifactKind.EXECUTION_CHECKPOINT,
                _artifacts.CHECKPOINT_FORMAT,
                key,
                produce,
            )

    async def snapshot_container(self, key: str) -> ArtifactManifest:
        """Publish a pause-consistent root-filesystem snapshot of this running execution.

        The workload is paused while its root is exported and resumed afterwards.
        Restore it with ``Sandbox.create(container_snapshot=key)``. The archive holds
        every file the workload wrote outside mounts and must be protected like it.

        Args:
            key: A new artifact key; see :func:`isolattice.validate_artifact_key`.

        Returns:
            The integrity manifest published with the snapshot.
        """

        async def produce(archive: Path) -> None:
            await self._session.snapshot_boundary(boundary, archive)
            await _validate_rootfs(archive)

        _require_enabled(self._instance.policy, Capability.SNAPSHOTS, "snapshotting")
        async with self._artifact_lock:
            boundary = self._running_boundary("snapshotted")
            self._require_unpaused("snapshotting")
            return await _publish(
                self._instance._owner,
                self._session,
                self._instance.sandbox_id,
                self.execution_id,
                ArtifactKind.CONTAINER_SNAPSHOT,
                _artifacts.ROOTFS_FORMAT,
                key,
                produce,
            )

    async def _launch(self, boundary: Boundary) -> asyncio.subprocess.Process:
        process = await self._session.start_boundary(boundary, self._request)
        self._process = process
        self._launched.set()
        return process

    async def _pump(
        self, reader: asyncio.StreamReader, stream: Literal["stdout", "stderr"]
    ) -> None:
        while chunk := await reader.read(_CHUNK_SIZE):
            if stream == "stdout":
                self._stdout_truncated |= _capture(
                    self._stdout, chunk, self._instance.policy.stdout_limit
                )
                item = OutputChunk("stdout", chunk)
            else:
                self._stderr_truncated |= _capture(
                    self._stderr, chunk, self._instance.policy.stderr_limit
                )
                item = OutputChunk("stderr", chunk)
            await self._queue.put(item)

    async def _write_stdin(self, writer: asyncio.StreamWriter, data: bytes) -> None:
        try:
            for offset in range(0, len(data), _CHUNK_SIZE):
                writer.write(data[offset : offset + _CHUNK_SIZE])
                await writer.drain()
            writer.close()
            await writer.wait_closed()
        except (BrokenPipeError, ConnectionResetError) as error:
            raise SandboxExecutionError(
                "workload closed stdin before input was delivered"
            ) from error

    def _check_stop(self) -> None:
        # Backends may absorb cancellation; never progress the workload after a stop.
        if self._cancel_requested:
            raise asyncio.CancelledError

    async def _execute(self) -> int:
        boundary = await self._allocate()
        self._check_stop()
        process = await self._launch(boundary)
        self._check_stop()
        if process.stdout is None or process.stderr is None:
            raise SandboxBackendError("backend attach process did not provide output pipes")
        try:
            async with asyncio.TaskGroup() as group:
                group.create_task(self._pump(process.stdout, "stdout"))
                group.create_task(self._pump(process.stderr, "stderr"))
                if self._request.stdin is not None:
                    if process.stdin is None:
                        raise SandboxBackendError("backend attach process did not provide stdin")
                    group.create_task(self._write_stdin(process.stdin, self._request.stdin))
                client_exit_code = await root_exit(process)
                await self._session.workload_exited(boundary)
        except BaseExceptionGroup as grouped:
            raise _sole_error(grouped) from None
        # Both pumps reached end of file, so the stream is complete before cleanup.
        self._output_done.set()
        return await self._session.exit_code(boundary, client_exit_code)

    async def _cleanup(self) -> TerminationReport | None:
        failures: list[BaseException] = []
        report: TerminationReport | None = None
        drains: list[asyncio.Task[bool]] = []
        if self._process is not None:
            drains.extend(
                asyncio.create_task(discard_remaining(reader))
                for reader in (self._process.stdout, self._process.stderr)
                if reader is not None
            )
            if self._process.stdin is not None:
                try:
                    self._process.stdin.close()
                except OSError as error:
                    failures.append(error)
        if self._boundary is not None:
            try:
                report = await self._session.terminate(
                    self._boundary, self._instance.policy.termination, self._force_requested
                )
            except BaseException as error:
                failures.append(error)
        if self._process is not None:
            try:
                await reap_attach(self._process)
            except BaseException as error:
                failures.append(error)
        try:
            await self._release_staging()
        except BaseException as error:
            failures.append(error)
        try:
            async with asyncio.timeout(_DRAIN_TIMEOUT):
                drain_results = await asyncio.gather(*drains, return_exceptions=True)
        except TimeoutError:
            for drain in drains:
                drain.cancel()
            await asyncio.gather(*drains, return_exceptions=True)
            drain_results = []
            failures.append(
                SandboxBackendError("backend output pipes did not close during cleanup")
            )
        failures.extend(result for result in drain_results if isinstance(result, BaseException))
        if report is not None and any(result is True for result in drain_results):
            report = replace(
                report, notes=(*report.notes, "unread output was discarded during cleanup")
            )
        raise_combined("boundary and attach cleanup failed", *failures)
        return report

    async def _run(self) -> ExecutionResult:
        loop = asyncio.get_running_loop()
        started = loop.time()
        exit_code: int | None = None
        failure: BaseException | None = None
        interrupted: asyncio.CancelledError | None = None
        timed_out = False
        startup_timed_out = False
        work: asyncio.Task[int] | None = None
        if not self._cancel_requested:
            work = asyncio.create_task(self._execute(), name=f"isolattice-work-{self.execution_id}")
            self._work = work
            timeout = self._request.timeout or self._instance.policy.execution_timeout
            stopper = asyncio.create_task(self._stop_requested.wait())
            launched = asyncio.create_task(self._launched.wait())
            try:
                # Allocation and backend start (image admission, verified isolation or
                # network enforcement) have their own bound; the execution deadline
                # only starts once the workload is launched.
                async with asyncio.timeout(self._instance.policy.startup_timeout) as scope:
                    done, _ = await asyncio.wait(
                        (work, stopper, launched), return_when=asyncio.FIRST_COMPLETED
                    )
                    if launched in done and not work.done() and not stopper.done():
                        scope.reschedule(loop.time() + timeout)
                        await asyncio.wait((work, stopper), return_when=asyncio.FIRST_COMPLETED)
            except TimeoutError:
                timed_out = not work.done()
                startup_timed_out = timed_out and not self._launched.is_set()
            except asyncio.CancelledError as error:
                if not work.done():
                    interrupted = error
                    self._cancel_requested = True
            finally:
                stopper.cancel()
                launched.cancel()
            deadline = self._begin_deadline()
            # A stop request already cancelled the work; a second cancellation would
            # interrupt the backend's own cancellation handling (e.g. reconciliation).
            if not work.done() and not work.cancelling():
                work.cancel()
            late = await wait_until(work, deadline)
            interrupted = interrupted or late
            if not work.done():
                self._abandon_late(
                    asyncio.create_task(self._late_cleanup(work)),
                    "the execution was unwinding",
                    interrupted,
                )
            if work.cancelled():
                failure = (
                    SandboxTimeoutError(
                        "execution did not start within its startup deadline"
                        if startup_timed_out
                        else "execution exceeded its deadline"
                    )
                    if timed_out
                    else asyncio.CancelledError()
                )
            elif (work_error := work.exception()) is not None:
                failure = work_error
            else:
                exit_code = work.result()
        else:
            failure = asyncio.CancelledError()
        deadline = self._begin_deadline()
        cleanup_task = asyncio.create_task(self._cleanup())
        late = await wait_until(cleanup_task, deadline)
        interrupted = interrupted or late
        if not cleanup_task.done():
            self._abandon_late(cleanup_task, "verifying termination", interrupted, failure)
        cleanup = await settle(cleanup_task)
        self._termination = cleanup.value
        if cleanup.error is not None:
            self._instance._cleanup_failures.append(cleanup.error)
        if failure is not None and _contains_uncertain_termination(failure):
            self._instance._cleanup_failures.append(failure)
        if isinstance(failure, SandboxTimeoutError):
            failure.report = self._termination
        if failure is None and interrupted is not None:
            failure = interrupted
        if failure is None and self._moving:
            # A moving checkpoint stopped the workload; its exit status is not a result.
            failure = asyncio.CancelledError()
        self._output_done.set()
        raise_combined("execution and cleanup failed", failure, cleanup.error)
        if exit_code is None or self._termination is None:
            raise SandboxBackendError("execution completed without a verified termination report")
        return ExecutionResult(
            sandbox_id=self._instance.sandbox_id,
            execution_id=self.execution_id,
            exit_code=exit_code,
            stdout=bytes(self._stdout),
            stderr=bytes(self._stderr),
            stdout_truncated=self._stdout_truncated,
            stderr_truncated=self._stderr_truncated,
            duration=loop.time() - started,
            termination=self._termination,
        )

    def _abandon_late(
        self,
        task: asyncio.Task[TerminationReport | None],
        phase: str,
        interrupted: asyncio.CancelledError | None,
        failure: BaseException | None = None,
    ) -> NoReturn:
        error = self._deadline_exceeded(phase)
        self._termination = error.report
        self._instance._emit(EventKind.TERMINATION_UNKNOWN, self.execution_id, phase=phase)
        self._instance._adopt_late_cleanup(task)
        self._instance._cleanup_failures.append(error)
        if isinstance(failure, SandboxTimeoutError):
            failure.report = error.report
        self._output_done.set()
        raise_with_cleanup("execution cleanup exceeded its deadline", error, failure, interrupted)

    async def output(self) -> AsyncGenerator[OutputChunk, None]:
        """Yield stdout/stderr with backpressure; exactly one consumer is allowed."""
        if self._stream_claimed:
            raise SandboxStateError("execution output already has a consumer")
        self._stream_claimed = True
        while True:
            if self._output_done.is_set() and self._queue.empty():
                return
            get = asyncio.create_task(self._queue.get())
            finished = asyncio.create_task(self._output_done.wait())
            try:
                done, _ = await asyncio.wait((get, finished), return_when=asyncio.FIRST_COMPLETED)
                if get in done:
                    yield get.result()
            finally:
                for task in (get, finished):
                    if not task.done():
                        task.cancel()
                await asyncio.gather(get, finished, return_exceptions=True)

    async def wait(self) -> ExecutionResult:
        """Wait for execution and cleanup; consume output concurrently to avoid backpressure."""
        try:
            result = await asyncio.shield(self._task)
        except asyncio.CancelledError as cancellation:
            cleanup_error: BaseException | None = None
            if not self._task.done():
                self._request_stop()
                outcome = await settle(self._task)
                if not isinstance(outcome.error, asyncio.CancelledError):
                    cleanup_error = outcome.error
            self._mark_observed()
            raise_with_cleanup(
                "execution wait cancelled and cleanup failed", cancellation, cleanup_error
            )
        except BaseException:
            self._mark_observed()
            raise
        self._mark_observed()
        return result

    async def cancel(self, *, force: bool = False) -> TerminationReport | None:
        """Cancel this execution's independent boundary and await owned cleanup."""
        self._request_stop(force=force)
        outcome = await settle(self._task)
        self._mark_observed()
        error = outcome.error
        if isinstance(error, asyncio.CancelledError):
            error = None
        elif isinstance(error, BaseExceptionGroup):
            # The requested cancellation is expected; report only the other failures.
            _, rest = error.split(asyncio.CancelledError)
            error = None if rest is None else _sole_error(rest)
        raise_combined("execution cancellation and cleanup failed", outcome.interrupted, error)
        return self._termination


def _with_egress_proxy(request: ExecutionRequest, proxy: str | None) -> ExecutionRequest:
    """Return ``request`` with the policy's proxy variables, refusing conflicts."""
    if proxy is None:
        return request
    conflicts = sorted(
        name
        for name in PROXY_ENVIRONMENT
        if name in request.environment and request.environment[name] != proxy
    )
    if conflicts:
        raise ValueError(
            f"request environment {', '.join(conflicts)} conflicts with the policy egress_proxy"
        )
    environment = dict(request.environment)
    environment.update(dict.fromkeys(PROXY_ENVIRONMENT, proxy))
    return replace(request, environment=environment)


class SandboxInstance:
    """An async owner of independent, per-execution backend boundaries."""

    def __init__(
        self,
        owner: Sandbox,
        session: BackendSession,
        policy: SandboxPolicy,
        sandbox_id: str,
        *,
        unmet_preferences: tuple[Capability, ...] = (),
        claim: ResourceClaim | None = None,
    ) -> None:
        self._owner = owner
        self._session = session
        self.policy = policy
        self.sandbox_id = sandbox_id
        self.unmet_preferences = unmet_preferences
        """Preferred capabilities the backend did not support when it was created."""
        self._claim = claim
        self._lock = asyncio.Lock()
        self._state: Literal["ready", "stopping", "closed", "failed"] = "ready"
        self._active: set[ExecutionHandle] = set()
        self._unobserved: dict[ExecutionHandle, BaseException] = {}
        self._cleanup_failures: list[BaseException] = []
        self._stop_task: asyncio.Task[tuple[TerminationReport, ...]] | None = None
        self._force_on_stop = False
        self._late_cleanups: set[asyncio.Task[TerminationReport | None]] = set()

    def _adopt_late_cleanup(self, task: asyncio.Task[TerminationReport | None]) -> None:
        self._late_cleanups.add(task)
        task.add_done_callback(self._late_cleanup_done)

    def _emit(
        self, kind: EventKind, execution_id: str | None = None, **detail: str | int | bool | None
    ) -> None:
        self._owner._emit(kind, self.sandbox_id, self._session.backend_name, execution_id, **detail)

    def _late_cleanup_done(self, task: asyncio.Task[TerminationReport | None]) -> None:
        self._late_cleanups.discard(task)
        if task.cancelled():
            self._emit(EventKind.LATE_CLEANUP_FAILED, error="CancelledError")
            return
        error = task.exception()
        if error is not None:
            self._emit(EventKind.LATE_CLEANUP_FAILED, error=type(error).__name__)
            return
        report = task.result()
        self._emit(
            EventKind.LATE_CLEANUP_FINISHED,
            released=report is not None and report.resources_released,
        )

    @property
    def state(self) -> Literal["ready", "stopping", "closed", "failed"]:
        """``ready`` while accepting executions, then ``stopping``, ``closed`` or ``failed``."""
        return self._state

    @property
    def pending_late_cleanups(self) -> int:
        """Background cleanups still running after their hard deadline was reported."""
        return len(self._late_cleanups)

    async def __aenter__(self) -> Self:
        if self._state != "ready":
            raise SandboxStateError("sandbox instance is not ready")
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        try:
            await self.close()
        except BaseException as cleanup:
            raise_combined("sandbox body and cleanup failed", exc, cleanup)

    def _execution_done(self, handle: ExecutionHandle) -> None:
        handle._output_done.set()
        self._active.discard(handle)
        if handle._task.cancelled():
            self._emit(EventKind.EXECUTION_FAILED, handle.execution_id, error="CancelledError")
            return
        error = handle._task.exception()
        if error is None:
            self._emit(
                EventKind.EXECUTION_FINISHED,
                handle.execution_id,
                exit_code=handle._task.result().exit_code,
            )
            return
        self._emit(EventKind.EXECUTION_FAILED, handle.execution_id, error=type(error).__name__)
        if not handle._observed:
            self._unobserved[handle] = error

    async def start(self, request: ExecutionRequest) -> ExecutionHandle:
        """Start a workload inside this instance and return its handle.

        Raises:
            TypeError: If ``request`` is not an ``ExecutionRequest``.
            SandboxStateError: If the instance is not running.
        """
        if not isinstance(request, ExecutionRequest):
            raise TypeError("request must be an ExecutionRequest")
        request = _with_egress_proxy(request, self.policy.egress_proxy)
        async with self._lock:
            if self._state != "ready":
                raise SandboxStateError("sandbox instance is not accepting executions")
            if len(self._active) >= self.policy.max_concurrent_executions:
                raise SandboxStateError("sandbox execution concurrency budget is exhausted")
            handle = ExecutionHandle(self, self._session, request, uuid.uuid4().hex)
            self._active.add(handle)
        self._emit(EventKind.EXECUTION_STARTED, handle.execution_id)
        return handle

    async def run(self, request: ExecutionRequest) -> ExecutionResult:
        """Execute while draining both streams into bounded result captures."""
        handle = await self.start(request)
        try:
            async for _ in handle.output():
                pass
            return await handle.wait()
        except BaseException as error:
            cleanup_error: BaseException | None = None
            if not handle._task.done():
                handle._request_stop()
                outcome = await settle(handle._task)
                handle._mark_observed()
                if not isinstance(outcome.error, asyncio.CancelledError):
                    cleanup_error = outcome.error
            raise_with_cleanup("execution failed and cleanup failed", error, cleanup_error)

    async def _stop(self) -> tuple[TerminationReport, ...]:
        handles = tuple(self._active)
        for handle in handles:
            handle._request_stop(force=self._force_on_stop)
        failures: list[BaseException] = []
        reports: list[TerminationReport] = []
        for handle in handles:
            outcome = await settle(handle._task)
            handle._mark_observed()
            if outcome.error is not None and not isinstance(outcome.error, asyncio.CancelledError):
                failures.append(outcome.error)
            if handle._termination is not None:
                reports.append(handle._termination)
        failures.extend(self._unobserved.values())
        for failure in self._cleanup_failures:
            if failure not in failures:
                failures.append(failure)
        if self._late_cleanups:
            failures.append(
                TerminationVerificationError(
                    "instance-wide backend resources were retained because boundary "
                    "cleanup is still running after its deadline"
                )
            )
        else:
            close = await settle(asyncio.create_task(self._session.close()))
            if close.error is not None:
                failures.append(close.error)
            if close.interrupted is not None:
                failures.append(close.interrupted)
        if not failures and self._claim is not None:
            # Claims are returned only after cleanup was verified; failures keep them.
            claim, self._claim = self._claim, None
            release = await settle(asyncio.create_task(self._owner._release_claim(claim)))
            failures.extend(
                error for error in (release.error, release.interrupted) if error is not None
            )
        if failures:
            self._state = "failed"
            self._emit(EventKind.SANDBOX_CLEANUP_FAILED, failures=len(failures))
            raise BaseExceptionGroup("sandbox instance cleanup failed", failures)
        self._state = "closed"
        self._owner._instance_closed(self)
        self._emit(EventKind.SANDBOX_CLOSED)
        return tuple(reports)

    async def _stop_owned(self, *, force: bool) -> tuple[TerminationReport, ...]:
        async with self._lock:
            if force:
                self._force_on_stop = True
                for handle in tuple(self._active):
                    handle._request_stop(force=True)
            if self._stop_task is None:
                self._state = "stopping"
                self._stop_task = asyncio.create_task(self._stop())
            task = self._stop_task
        outcome = await settle(task)
        raise_combined("sandbox stop cancelled or failed", outcome.interrupted, outcome.error)
        assert outcome.value is not None
        return outcome.value

    async def stop(self) -> tuple[TerminationReport, ...]:
        """Freeze admissions, stop owned executions and verify their cleanup."""
        return await self._stop_owned(force=False)

    async def kill(self) -> tuple[TerminationReport, ...]:
        """Escalate active execution boundaries to forced termination."""
        return await self._stop_owned(force=True)

    async def close(self) -> None:
        """Stop the instance and verify cleanup; equivalent to ``stop()``."""
        await self.stop()

    @property
    def workspace_path(self) -> str | None:
        """Persistent workspace path seen by workloads, when the policy requested one."""
        return self._session.workspace_path

    async def snapshot(self, key: str) -> ArtifactManifest:
        """Publish a cold workspace snapshot and its SHA-256 manifest to the artifact store.

        No execution may be active; new executions are refused until it finishes.

        Args:
            key: A new artifact key; see :func:`isolattice.validate_artifact_key`.

        Returns:
            The integrity manifest published with the snapshot.
        """
        if not self.policy.workspace:
            raise SandboxCapabilityError("snapshots require a policy with workspace=True")
        _require_enabled(self.policy, Capability.SNAPSHOTS, "snapshotting")

        async def produce(archive: Path) -> None:
            await self._session.export_workspace(archive)
            await _validate_workspace(archive)

        async with self._lock:
            if self._state != "ready":
                raise SandboxStateError("sandbox instance is not ready for a snapshot")
            if self._active:
                raise SandboxStateError("cold snapshots require no active executions")
            return await _publish(
                self._owner,
                self._session,
                self.sandbox_id,
                None,
                ArtifactKind.WORKSPACE_SNAPSHOT,
                _artifacts.WORKSPACE_FORMAT,
                key,
                produce,
            )

    async def restore(
        self,
        key: str,
        *,
        timeout: float | None = None,  # noqa: ASYNC109 - the resumed execution's timeout
        keep_connections: bool = False,
    ) -> ExecutionHandle:
        """Resume a verified execution checkpoint as a new owned execution.

        CRIU always restores into a new process tree; it cannot merge state into a
        process that is already running.

        Args:
            key: The artifact key of an execution checkpoint from this backend.
            timeout: Execution timeout for the resumed workload.
            keep_connections: Restore the checkpoint's established TCP connections
                open instead of closing them. Backends that cannot do so refuse the
                restore with ``SandboxCapabilityError`` before it starts; see the
                backend's checkpoint documentation for its conditions.

        Returns:
            The handle of the resumed execution.
        """
        if type(keep_connections) is not bool:
            raise TypeError("keep_connections must be a bool")
        _require_enabled(self.policy, Capability.CHECKPOINTS, "restoring a checkpoint")
        request = ExecutionRequest(argv=(_RESTORED_ARGV,), timeout=timeout)
        staging, archive = await _fetch(
            self._owner,
            self._session,
            self.sandbox_id,
            key,
            ArtifactKind.EXECUTION_CHECKPOINT,
            _artifacts.CHECKPOINT_FORMAT,
            None,
        )
        try:
            async with self._lock:
                if self._state != "ready":
                    raise SandboxStateError("sandbox instance is not accepting executions")
                if len(self._active) >= self.policy.max_concurrent_executions:
                    raise SandboxStateError("sandbox execution concurrency budget is exhausted")
                handle = ExecutionHandle(
                    self,
                    self._session,
                    request,
                    uuid.uuid4().hex,
                    restore_source=archive,
                    staging=staging,
                    keep_connections=keep_connections,
                )
                self._active.add(handle)
        except BaseException as error:
            cleanup = await settle(asyncio.create_task(_artifacts.unstage(staging)))
            raise_with_cleanup(
                "checkpoint restore and staging cleanup failed",
                error,
                cleanup.error,
                cleanup.interrupted,
            )
        self._emit(EventKind.EXECUTION_STARTED, handle.execution_id, restored=True)
        return handle


class Sandbox:
    """Explicit async owner for instances of a selected backend."""

    def __init__(
        self,
        *,
        backend: Backend,
        artifact_store: ArtifactStore | None = None,
        artifact_signer: ArtifactSigner | None = None,
        trusted_artifact_verifiers: Mapping[str, ArtifactVerifier] | None = None,
        require_signed_artifacts: bool = False,
        event_sink: EventSink | None = None,
        staging_directory: str | os.PathLike[str] | None = None,
        policy_validators: Sequence[PolicyValidator] = (),
        artifact_secrets: Sequence[str | bytes] = (),
        max_instances: int | None = None,
        resource_controller: ResourceController | None = None,
        tenant: str = "default",
    ) -> None:
        """Own instances of ``backend``.

        Args:
            backend: The backend that prepares every instance.
            artifact_store: Where snapshots and checkpoints are published; artifact
                operations fail closed when it is omitted.
            artifact_signer: Optional caller-owned signer used for every published
                snapshot and checkpoint.
            trusted_artifact_verifiers: Caller-configured verifiers keyed by their
                explicit trusted key IDs. Signed artifacts always require a matching
                verifier, even when signatures are not required for unsigned artifacts.
            require_signed_artifacts: Reject unsigned artifacts during restore and
                require a signer for publication.
            event_sink: Receives lifecycle events; defaults to :class:`LoggingEventSink`.
            staging_directory: Parent of private per-operation staging directories;
                defaults to the system temporary directory. Staged checkpoints hold
                workload memory, so it must be as protected as the workload.
            policy_validators: Admission checks run in order by ``create()`` before
                any backend work; any refusal or failure refuses the policy.
            artifact_secrets: Values that must never leave in a snapshot or
                checkpoint. Each archive's raw bytes are scanned before
                publication and refused if any value appears; encoded, compressed
                or split copies are not detected.
            max_instances: The most instances this owner may hold at once.
            resource_controller: Admits every instance's
                :class:`~isolattice.ResourceClaim` before backend work.
            tenant: The tenant this owner's claims are charged to.

        Raises:
            TypeError: If an argument has the wrong type.
            ValueError: If trusted verifier IDs do not match or required verification
                has no trusted keys.
        """
        if not isinstance(backend, Backend):
            raise TypeError("backend must be a Backend")
        if artifact_store is not None and not isinstance(artifact_store, ArtifactStore):
            raise TypeError("artifact_store must be an ArtifactStore")
        if artifact_signer is not None and not isinstance(artifact_signer, ArtifactSigner):
            raise TypeError("artifact_signer must be an ArtifactSigner")
        if artifact_signer is not None:
            ArtifactSignature(artifact_signer.algorithm, artifact_signer.key_id, b"metadata")
        if trusted_artifact_verifiers is not None and not isinstance(
            trusted_artifact_verifiers, Mapping
        ):
            raise TypeError("trusted_artifact_verifiers must be a mapping")
        if not isinstance(require_signed_artifacts, bool):
            raise TypeError("require_signed_artifacts must be a bool")
        verifiers: dict[str, ArtifactVerifier] = {}
        for key_id, verifier in (trusted_artifact_verifiers or {}).items():
            if not isinstance(key_id, str) or not isinstance(verifier, ArtifactVerifier):
                raise TypeError(
                    "trusted artifact verifiers must map string IDs to ArtifactVerifier"
                )
            if verifier.key_id != key_id:
                raise ValueError("trusted verifier mapping keys must match verifier key_id values")
            ArtifactSignature(verifier.algorithm, key_id, b"metadata")
            verifiers[key_id] = verifier
        if require_signed_artifacts and not verifiers:
            raise ValueError("required signed artifacts need at least one trusted verifier")
        if event_sink is not None and not isinstance(event_sink, EventSink):
            raise TypeError("event_sink must be an EventSink")
        if staging_directory is not None and not isinstance(staging_directory, (str, os.PathLike)):
            raise TypeError("staging_directory must be a path")
        if isinstance(policy_validators, (str, bytes)) or not isinstance(
            policy_validators, Sequence
        ):
            raise TypeError("policy_validators must be a sequence of PolicyValidator")
        validators = tuple(policy_validators)
        if not all(isinstance(validator, PolicyValidator) for validator in validators):
            raise TypeError("policy_validators must contain PolicyValidator instances")
        self._policy_validators = validators
        if isinstance(artifact_secrets, (str, bytes)) or not isinstance(artifact_secrets, Sequence):
            raise TypeError("artifact_secrets must be a sequence of str or bytes")
        secrets: list[bytes] = []
        for secret in artifact_secrets:
            if not isinstance(secret, (str, bytes)):
                raise TypeError("artifact_secrets must contain str or bytes values")
            data = secret.encode() if isinstance(secret, str) else bytes(secret)
            if not _MIN_SECRET_BYTES <= len(data) <= _MAX_SECRET_BYTES:
                raise ValueError(
                    f"artifact secrets must be {_MIN_SECRET_BYTES} to {_MAX_SECRET_BYTES} bytes"
                )
            secrets.append(data)
        if len(secrets) > _MAX_ARTIFACT_SECRETS:
            raise ValueError(f"at most {_MAX_ARTIFACT_SECRETS} artifact secrets are supported")
        self._artifact_secrets = tuple(dict.fromkeys(secrets))
        if max_instances is not None and (type(max_instances) is not int or max_instances < 1):
            raise ValueError("max_instances must be a positive integer or None")
        self._max_instances = max_instances
        self._admitting = 0
        if resource_controller is not None and not isinstance(
            resource_controller, ResourceController
        ):
            raise TypeError("resource_controller must be a ResourceController")
        self._resource_controller = resource_controller
        self._tenant = validate_tenant(tenant)
        self._backend = backend
        self._artifact_store = artifact_store
        self._artifact_signer = artifact_signer
        self._trusted_artifact_verifiers = MappingProxyType(verifiers)
        self._require_signed_artifacts = require_signed_artifacts
        self._event_sink = event_sink if event_sink is not None else LoggingEventSink()
        self._staging_directory = None if staging_directory is None else Path(staging_directory)
        self._instances: set[SandboxInstance] = set()
        self._lock = asyncio.Lock()
        self._state = "open"
        self._close_task: asyncio.Task[None] | None = None

    def _require_store(self) -> ArtifactStore:
        if self._artifact_store is None:
            raise SandboxCapabilityError(
                "snapshots and checkpoints require Sandbox(artifact_store=...)"
            )
        return self._artifact_store

    def _emit(
        self,
        kind: EventKind,
        sandbox_id: str,
        backend: str,
        execution_id: str | None,
        **detail: str | int | bool | None,
    ) -> None:
        try:
            self._event_sink.emit(
                SandboxEvent(
                    kind=kind,
                    sandbox_id=sandbox_id,
                    backend=backend,
                    execution_id=execution_id,
                    detail=detail,
                )
            )
        except Exception:
            # Telemetry must never interrupt containment or cleanup.
            _logger.exception("isolattice event sink failed for %s", kind.value)

    async def __aenter__(self) -> Self:
        if self._state != "open":
            raise SandboxStateError("sandbox owner is closed")
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        try:
            await self.close()
        except BaseException as cleanup:
            raise_combined("sandbox body and cleanup failed", exc, cleanup)

    async def _release_claim(self, claim: ResourceClaim) -> None:
        if self._resource_controller is not None:
            await self._resource_controller.release(claim)

    async def health(self) -> SandboxHealth:
        """Probe the backend now and combine the result with the owner's capacity.

        Discovery failures are reported in the result instead of raised.
        """
        diagnostics = self.diagnostics()
        try:
            report = await self._backend.discover()
        except Exception as error:
            detail = f"{type(error).__name__}: {error}"[:300]
            return SandboxHealth(False, None, detail, diagnostics, self._max_instances)
        if not isinstance(report, BackendReport):
            return SandboxHealth(
                False,
                None,
                "discover() returned no BackendReport",
                diagnostics,
                self._max_instances,
            )
        return SandboxHealth(
            report.available, report, report.error, diagnostics, self._max_instances
        )

    async def list_artifacts(self, prefix: str = "") -> tuple[str, ...]:
        """Return the sorted keys of complete artifacts whose key starts with ``prefix``.

        Raises:
            SandboxCapabilityError: No artifact store is configured, or it cannot list.
        """
        if not isinstance(prefix, str):
            raise TypeError("prefix must be a string")
        keys = await self._require_store().list(prefix)
        return tuple(sorted(key for key in keys if key.startswith(prefix)))

    async def delete_artifact(self, key: str) -> bool:
        """Delete an artifact and its manifest; return whether one existed."""
        validate_artifact_key(key)
        deleted = await self._require_store().delete(key)
        if deleted:
            self._emit(EventKind.ARTIFACT_DELETED, "", "", None, key=key)
        return deleted

    async def discover(self) -> tuple[BackendReport, ...]:
        """Probe the backend and return its capability reports."""
        if self._state != "open":
            raise SandboxStateError("sandbox owner is closed")
        return (await self._backend.discover(),)

    def diagnostics(self) -> SandboxDiagnostics:
        """Return a snapshot of this owner's in-memory state.

        The snapshot performs no I/O and contains no argv, environment or output.
        """
        from . import __version__

        return SandboxDiagnostics(
            state=self._state,
            backend=type(self._backend).__name__,
            version=__version__,
            instances=tuple(
                InstanceDiagnostics(
                    sandbox_id=instance.sandbox_id,
                    backend=instance._session.backend_name,
                    state=instance._state,
                    active_executions=len(instance._active),
                    pending_late_cleanups=len(instance._late_cleanups),
                    unobserved_failures=len(instance._unobserved),
                    cleanup_failures=len(instance._cleanup_failures),
                )
                for instance in sorted(self._instances, key=lambda item: item.sandbox_id)
            ),
        )

    async def create(
        self,
        *,
        policy: SandboxPolicy | None = None,
        workspace_snapshot: str | None = None,
        container_snapshot: str | None = None,
    ) -> SandboxInstance:
        """Prepare an instance, optionally from verified snapshots in the artifact store.

        Args:
            policy: The required security policy; defaults to ``SandboxPolicy()``.
            workspace_snapshot: Key of a workspace snapshot that populates the workspace.
            container_snapshot: Key of a container snapshot every execution starts from.

        Returns:
            The ready instance, owned by this sandbox.
        """
        selected = policy if policy is not None else SandboxPolicy()
        if not isinstance(selected, SandboxPolicy):
            raise TypeError("policy must be a SandboxPolicy")
        for key in (workspace_snapshot, container_snapshot):
            if key is not None:
                validate_artifact_key(key)
                self._require_store()
        if workspace_snapshot is not None and not selected.workspace:
            raise SandboxCapabilityError("restoring a snapshot requires workspace=True")
        if workspace_snapshot is not None or container_snapshot is not None:
            _require_enabled(selected, Capability.SNAPSHOTS, "restoring a snapshot")
        if self._state != "open":
            raise SandboxStateError("sandbox owner is closed")
        run_validators(self._policy_validators, selected)
        async with self._lock:
            if self._state != "open":
                raise SandboxStateError("sandbox owner is closed")
            if (
                self._max_instances is not None
                and len(self._instances) + self._admitting >= self._max_instances
            ):
                raise SandboxQuotaError(
                    f"this sandbox owner already holds its maximum of {self._max_instances} "
                    "instances"
                )
            self._admitting += 1
        try:
            return await self._admit(selected, workspace_snapshot, container_snapshot)
        finally:
            self._admitting -= 1

    async def _preferences(self, policy: SandboxPolicy) -> tuple[Capability, ...]:
        if not policy.preferred_capabilities:
            return ()
        report = await self._backend.discover()
        if not isinstance(report, BackendReport):
            raise SandboxBackendError("discover() returned no BackendReport")
        unmet = (
            unmet_preferences(policy, report)
            if report.available
            else (policy.preferred_capabilities)
        )
        if unmet and not policy.accept_unmet_preferences:
            names = ", ".join(item.value for item in unmet)
            raise SandboxCapabilityError(
                f"preferred capabilities are not supported: {names}; set "
                "accept_unmet_preferences=True to run without them"
            )
        return unmet

    async def _admit(
        self,
        selected: SandboxPolicy,
        workspace_snapshot: str | None,
        container_snapshot: str | None,
    ) -> SandboxInstance:
        unmet = await self._preferences(selected)
        sandbox_id = uuid.uuid4().hex
        claim: ResourceClaim | None = None
        if self._resource_controller is not None:
            claim = ResourceClaim.from_policy(self._tenant, sandbox_id, selected)
            await self._resource_controller.acquire(claim)
        try:
            session = await self._backend.prepare(selected, sandbox_id)
        except BaseException as error:
            if claim is None:
                raise
            release = await settle(asyncio.create_task(self._release_claim(claim)))
            raise_with_cleanup(
                "instance preparation and quota release failed",
                error,
                release.error,
                release.interrupted,
            )
        try:
            if container_snapshot is not None:
                await self._import(
                    session,
                    sandbox_id,
                    container_snapshot,
                    ArtifactKind.CONTAINER_SNAPSHOT,
                    _artifacts.ROOTFS_FORMAT,
                    _validate_rootfs,
                    session.import_root,
                )
            if workspace_snapshot is not None:
                await self._import(
                    session,
                    sandbox_id,
                    workspace_snapshot,
                    ArtifactKind.WORKSPACE_SNAPSHOT,
                    _artifacts.WORKSPACE_FORMAT,
                    _validate_workspace,
                    session.import_workspace,
                )
            async with self._lock:
                if self._state != "open":
                    raise SandboxStateError("sandbox owner closed during backend preparation")
                instance = SandboxInstance(
                    self, session, selected, sandbox_id, unmet_preferences=unmet, claim=claim
                )
                self._instances.add(instance)
        except BaseException as error:
            close = await settle(asyncio.create_task(session.close()))
            release_errors: tuple[BaseException | None, ...] = ()
            if claim is not None and close.error is None and close.interrupted is None:
                release = await settle(asyncio.create_task(self._release_claim(claim)))
                release_errors = (release.error, release.interrupted)
            raise_with_cleanup(
                "instance preparation and session cleanup failed",
                error,
                close.interrupted,
                close.error,
                *release_errors,
            )
        self._emit(EventKind.SANDBOX_CREATED, sandbox_id, session.backend_name, None)
        if unmet:
            self._emit(
                EventKind.PREFERENCE_UNMET,
                sandbox_id,
                session.backend_name,
                None,
                capabilities=",".join(item.value for item in unmet),
            )
        return instance

    async def _import(
        self,
        session: BackendSession,
        sandbox_id: str,
        key: str,
        kind: ArtifactKind,
        archive_format: str,
        validate: Callable[[Path], Awaitable[None]],
        load: Callable[[Path], Awaitable[None]],
    ) -> None:
        staging, archive = await _fetch(
            self, session, sandbox_id, key, kind, archive_format, validate
        )
        failure: BaseException | None = None
        try:
            await load(archive)
        except BaseException as error:
            failure = error
        cleanup = await settle(asyncio.create_task(_artifacts.unstage(staging)))
        raise_combined(
            "artifact import and staging cleanup failed",
            failure,
            cleanup.error,
            cleanup.interrupted,
        )

    def _instance_closed(self, instance: SandboxInstance) -> None:
        self._instances.discard(instance)

    async def _close(self) -> None:
        tasks = [asyncio.create_task(instance.close()) for instance in tuple(self._instances)]
        failures: list[BaseException] = []
        for task in tasks:
            outcome = await settle(task)
            if outcome.error is not None:
                failures.append(outcome.error)
        if failures:
            self._state = "failed"
            raise BaseExceptionGroup("sandbox owner cleanup failed", failures)
        self._state = "closed"

    async def close(self) -> None:
        """Close the owner, stopping every instance it created."""
        async with self._lock:
            if self._close_task is None:
                self._state = "closing"
                self._close_task = asyncio.create_task(self._close())
            task = self._close_task
        outcome = await settle(task)
        raise_combined(
            "sandbox owner close cancelled or failed", outcome.interrupted, outcome.error
        )
