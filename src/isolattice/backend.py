"""Extension contract for sandbox backends.

A backend turns a :class:`~isolattice.SandboxPolicy` into owned, identity-bound
execution boundaries. Implement :class:`Backend` and :class:`BackendSession` to add
a backend; the runtime owns ordering, deadlines, output streaming and cleanup.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
from abc import abstractmethod
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, NoReturn

from ._async import raise_with_cleanup, settle
from .contracts import ExtensionPoint
from .errors import BackendPreparationError, SandboxCapabilityError
from .termination import TerminationProgress

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping
    from pathlib import Path

    from .models import (
        BackendReport,
        ExecutionRequest,
        ResourceUsage,
        SandboxPolicy,
        TerminationPolicy,
        TerminationReport,
    )

__all__ = [
    "Backend",
    "BackendSession",
    "Boundary",
    "RecoveryBoundary",
    "RecoveryContext",
    "RecoveryResource",
    "RecoveryState",
]


@dataclass(frozen=True, slots=True)
class RecoveryResource:
    """Durable evidence for one instance-wide backend resource.

    ``identifier`` is an original immutable backend ID, or ``None`` when the
    backend does not provide one. ``owner_id`` identifies the original parent
    boundary when a resource belongs to an execution. A resource name or mutable
    label is never an ID.

    A ``kind`` ending in ``-intent`` records that an allocation is about to be
    requested; backends persist it before contacting the engine or cluster. Once
    the request has returned, the backend records the confirmed resource under the
    base kind and the same name. An intent without a confirmation means the
    allocation outcome is uncertain.
    """

    kind: str
    name: str
    identifier: str | None = None
    owner_id: str | None = None


@dataclass(frozen=True, slots=True)
class RecoveryBoundary:
    """An execution allocation, including an incomplete allocation intent."""

    execution_id: str
    kind: str | None = None
    name: str | None = None
    identifier: str | None = None


@dataclass(frozen=True, slots=True)
class RecoveryState:
    """Persisted evidence belonging to one backend session.

    ``ready`` is true only after preparation completed. It does not decide whether
    recovery is possible: evidence from an interrupted preparation is still passed
    to :meth:`Backend.reconcile_recoverable`, which may release only the resources
    whose identity and ownership the evidence proves.
    """

    backend: str
    allocation_token: str = field(repr=False)
    ready: bool
    resources: tuple[RecoveryResource, ...]
    boundaries: tuple[RecoveryBoundary, ...]


@dataclass(frozen=True, slots=True)
class RecoveryContext:
    """Journal-owned allocation token and async resource evidence recorder.

    The server persists ``allocation_token`` before passing this context to a
    backend. Per-resource tokens distinguish allocations but remain mutable
    metadata, not immutable backend identifiers.
    """

    allocation_token: str = field(repr=False)
    record_resource: Callable[[RecoveryResource], Awaitable[None]] = field(repr=False)

    def resource_token(self, kind: str, name: str) -> str:
        """Derive a distinct token for a named resource in this allocation."""
        message = f"{kind}\0{name}".encode()
        return hmac.new(bytes.fromhex(self.allocation_token), message, hashlib.sha256).hexdigest()


@dataclass(slots=True)
class Boundary:
    """One backend-owned execution boundary, identified by an immutable backend ID.

    Attributes:
        boundary_id: Immutable identity the backend uses for every later operation.
        name: Human-readable resource name used in reconciliation notes.
        sandbox_id: Owning sandbox instance.
        execution_id: Owning execution.
        start_requested: Whether a start was requested, so termination must prevent
            a delayed start.
        restore_source: Verified checkpoint the boundary resumes, if any.
    """

    boundary_id: str
    name: str
    sandbox_id: str
    execution_id: str
    start_requested: bool = False
    restore_source: Path | None = None
    termination_progress: TerminationProgress = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        self.termination_progress = TerminationProgress(self.boundary_id)


class BackendSession(ExtensionPoint):
    """Trusted, cancellation-safe handoff of registered resources to the runtime.

    Creation must register accepted allocations or report uncertain ownership,
    including on cancellation. A failed or cancelled start must reap any local client
    not returned to the caller; the runtime terminates the registered boundary.
    Sessions own instance-wide resources (aggregate budgets, workspaces) and
    release them in :meth:`close`. Failed cleanup must retain its identity and
    be safe to retry; a successful close must be idempotent.

    Optional features fail closed with :class:`~isolattice.SandboxCapabilityError`
    unless a subclass overrides them.

    Attributes:
        backend_name: Stable backend name recorded in artifact manifests and events.
    """

    backend_name: str
    contract_version = 3

    def recovery_boundary_kind(self) -> str:
        """Return the backend resource type used for a recorded execution boundary."""
        return "boundary"

    @property
    def workspace_path(self) -> str | None:
        """Path of the persistent instance workspace as seen by workloads."""
        return None

    @abstractmethod
    async def create_boundary(
        self,
        request: ExecutionRequest,
        sandbox_id: str,
        execution_id: str,
        register: Callable[[Boundary], None],
    ) -> Boundary:
        """Allocate an unstarted boundary and register it before returning.

        Args:
            request: The execution to prepare.
            sandbox_id: Owning sandbox instance.
            execution_id: Owning execution.
            register: Callback that hands the boundary to the runtime; call it as
                soon as the backend may have accepted the allocation.

        Returns:
            The registered boundary.
        """

    @abstractmethod
    async def start_boundary(
        self, boundary: Boundary, request: ExecutionRequest
    ) -> asyncio.subprocess.Process:
        """Start the boundary and return the attached client process.

        The process must expose stdout and stderr pipes, and stdin when the
        request supplies input.
        """

    @abstractmethod
    async def workload_exited(self, boundary: Boundary) -> None:
        """Handle the root workload's exit before its output is drained.

        Backends whose descendants can outlive the root and hold inherited
        output pipes must end the boundary here so draining reaches EOF.
        """

    @abstractmethod
    async def exit_code(self, boundary: Boundary, client_exit_code: int) -> int:
        """Return the workload's authoritative exit code."""

    @abstractmethod
    async def terminate(
        self,
        boundary: Boundary,
        policy: TerminationPolicy,
        force_requested: asyncio.Event,
    ) -> TerminationReport:
        """Terminate and release the boundary, verifying it is empty.

        A failed attempt retains the original identity and can be retried.
        Backends using :func:`~isolattice.terminate_boundary` pass the boundary's
        ``termination_progress`` so acknowledged removals survive retries.

        Raises:
            TerminationVerificationError: Emptiness or release could not be verified.
        """

    async def close(self) -> None:
        """Release instance resources after termination, safely retrying failures."""
        return

    async def export_workspace(self, destination: Path) -> None:
        """Write the quiesced workspace as an uncompressed tar archive.

        Raises:
            SandboxCapabilityError: The session has no workspace.
        """
        raise SandboxCapabilityError("this backend session has no workspace to snapshot")

    async def import_workspace(self, source: Path) -> None:
        """Populate the empty workspace from a validated tar archive.

        Raises:
            SandboxCapabilityError: The session has no workspace.
        """
        raise SandboxCapabilityError("this backend session has no workspace to restore")

    async def checkpoint(
        self, boundary: Boundary, destination: Path, *, leave_running: bool = True
    ) -> None:
        """Checkpoint a running boundary to ``destination``.

        With ``leave_running=False`` the workload must not run after its state was
        captured, so a restore elsewhere moves it instead of duplicating it; the
        runtime then terminates and verifies the boundary as usual.

        Raises:
            SandboxCapabilityError: The session does not support checkpoints.
        """
        raise SandboxCapabilityError("this backend session does not support checkpoints")

    async def artifact_environment(self) -> Mapping[str, str]:
        """Describe the engine state a checkpoint depends on.

        The runtime records the values in every execution checkpoint's manifest,
        signs them with it and passes them back to :meth:`check_restore_environment`
        before the checkpoint is restored. Snapshots are portable and record nothing.
        """
        return {}

    async def check_restore_environment(self, recorded: Mapping[str, str]) -> None:
        """Refuse a checkpoint whose recorded environment this session cannot restore.

        ``recorded`` is empty for checkpoints published before environments were
        recorded; the restore itself then remains the only compatibility check.

        Raises:
            SandboxArtifactError: The recorded environment is incompatible.
        """
        return

    async def boundary_usage(self, boundary: Boundary) -> ResourceUsage:
        """Read the current resource usage of a running boundary.

        Raises:
            SandboxCapabilityError: The session cannot observe resource usage.
        """
        raise SandboxCapabilityError("this backend session does not report resource usage")

    async def restore_boundary(
        self,
        source: Path,
        sandbox_id: str,
        execution_id: str,
        register: Callable[[Boundary], None],
        *,
        keep_connections: bool = False,
    ) -> Boundary:
        """Allocate a boundary from a verified checkpoint; starting it resumes it.

        With ``keep_connections=True`` the established TCP connections captured in the
        checkpoint must be restored open; a session that cannot do so must refuse
        before restoring rather than close them.

        Raises:
            SandboxCapabilityError: The session does not support checkpoints.
        """
        raise SandboxCapabilityError("this backend session does not support checkpoints")

    async def pause_boundary(self, boundary: Boundary) -> None:
        """Freeze every process of a running boundary and verify that it is frozen.

        If pausing fails or is cancelled, the implementation must try to leave the
        boundary running and report both failures. :meth:`terminate` must still end
        a paused boundary, resuming it first when graceful termination needs that.

        Raises:
            SandboxCapabilityError: The session does not support pausing.
        """
        raise SandboxCapabilityError("this backend session does not support pause and resume")

    async def resume_boundary(self, boundary: Boundary) -> None:
        """Thaw a boundary frozen by :meth:`pause_boundary` and verify that it runs.

        Resuming a boundary that is already running must succeed, so a resume whose
        outcome was uncertain can be retried.

        Raises:
            SandboxCapabilityError: The session does not support pausing.
        """
        raise SandboxCapabilityError("this backend session does not support pause and resume")

    async def snapshot_boundary(self, boundary: Boundary, destination: Path) -> None:
        """Write a quiesced root-filesystem tar of a running boundary, leaving it running.

        Raises:
            SandboxCapabilityError: The session does not support container snapshots.
        """
        raise SandboxCapabilityError("this backend session does not support container snapshots")

    async def import_root(self, source: Path) -> None:
        """Run this session's executions from a validated root-filesystem snapshot.

        Raises:
            SandboxCapabilityError: The session does not support container snapshots.
        """
        raise SandboxCapabilityError("this backend session does not support container snapshots")


class Backend(ExtensionPoint):
    """Discovers its capabilities and prepares policy-enforcing sessions."""

    contract_version = 3

    @abstractmethod
    async def discover(self) -> BackendReport:
        """Return verified capability evidence for this backend's current host."""

    @abstractmethod
    async def prepare(self, policy: SandboxPolicy, sandbox_id: str) -> BackendSession:
        """Validate ``policy`` and prepare a session that enforces it.

        If cleanup of a partially allocated session fails, raise a
        :class:`~isolattice.BackendPreparationError` retaining that session and
        the cleanup error, grouped with the original preparation failure.
        When allocation acceptance is unknown without a session, raise
        :class:`~isolattice.TerminationVerificationError` for reconciliation.

        Raises:
            SandboxCapabilityError: A required guarantee cannot be enforced.
            BackendPreparationError: A partially allocated session still needs cleanup.
        """

    async def prepare_recoverable(
        self, policy: SandboxPolicy, sandbox_id: str, recovery: RecoveryContext
    ) -> BackendSession:
        """Prepare a remotely journaled session.

        Backends that support durable recovery override this method. They record
        an ``-intent`` resource before requesting each allocation and its confirmed
        identity as soon as the request returns, before any further preparation
        work. The default permits normal execution but does not enable automatic
        crash recovery.
        """
        return await self.prepare(policy, sandbox_id)

    async def reconcile_recoverable(
        self,
        sandbox_id: str,
        policy: TerminationPolicy,
        recovery: RecoveryState | None,
    ) -> tuple[TerminationReport, ...]:
        """Reconcile a lost session using its original durable evidence.

        ``recovery`` may describe an interrupted preparation (``ready`` is false).
        A backend may then release only resources with confirmed, verified
        identity. It must reject missing, ambiguous or mismatched evidence, and any
        unconfirmed ``-intent``, unless it can independently prove that no owned
        resources remain. Rejection leaves every resource untouched.

        Raises:
            SandboxCapabilityError: This backend cannot reconcile durable evidence.
            TerminationVerificationError: Evidence is insufficient or a resource
                could not be verified released.
        """
        raise SandboxCapabilityError(
            f"{type(self).__name__} cannot reconcile with durable identity evidence"
        )

    async def reconcile(
        self, sandbox_id: str, policy: TerminationPolicy
    ) -> tuple[TerminationReport, ...]:
        """Terminate and release every resource still owned by a lost session.

        A backend may implement this only when it can independently prove original
        resource identity without a saved session. Names and mutable labels are not
        sufficient evidence. Backends unable to prove identity must refuse.
        Remote servers use :meth:`reconcile_recoverable` with durable evidence.

        Args:
            sandbox_id: The 32-character lowercase hexadecimal ID passed to
                :meth:`prepare` for the lost session.
            policy: Termination attempts and deadlines for each owned boundary.

        Returns:
            One verified report per boundary that still existed.

        Raises:
            SandboxCapabilityError: This backend cannot find a lost session's resources.
            TerminationVerificationError: A resource could not be verified released.
        """
        raise SandboxCapabilityError(f"{type(self).__name__} cannot reconcile lost sessions")


def _recovery_backend(backend: Backend) -> str:
    cls = type(backend)
    return f"{cls.__module__}:{cls.__qualname__}"


async def _cleanup_failed_preparation(
    session: BackendSession, failure: BaseException, message: str
) -> NoReturn:
    cleanup = await settle(asyncio.create_task(session.close()))
    retained = (
        BackendPreparationError(session, cleanup.error) if cleanup.error is not None else None
    )
    raise_with_cleanup(message, failure, cleanup.interrupted, retained)


def _preparation_session(error: BaseException) -> BackendSession | None:
    if isinstance(error, BackendPreparationError):
        return error.session
    if isinstance(error, BaseExceptionGroup):
        for child in error.exceptions:
            session = _preparation_session(child)
            if session is not None:
                return session
    return None
