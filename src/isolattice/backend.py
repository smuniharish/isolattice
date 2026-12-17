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
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, NoReturn

from ._async import raise_with_cleanup, settle
from .contracts import ExtensionPoint
from .errors import BackendPreparationError, SandboxCapabilityError
from .models import ExecutionRequest, SandboxPolicy, TerminationPolicy
from .termination import TerminationProgress

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from .models import BackendReport, ResourceUsage, TerminationReport

__all__ = [
    "Backend",
    "BackendSession",
    "Boundary",
    "BoundaryCheckpointRequest",
    "BoundaryCreationRequest",
    "BoundaryRestoreRequest",
    "BoundarySnapshotRequest",
    "BoundaryStartRequest",
    "BoundaryTerminationRequest",
    "ExitCodeRequest",
    "PreparationRequest",
    "ReconciliationRequest",
    "RecoverablePreparationRequest",
    "RecoverableReconciliationRequest",
    "RecoveryBoundary",
    "RecoveryContext",
    "RecoveryResource",
    "RecoveryState",
    "RestoreEnvironmentRequest",
    "RootImportRequest",
    "WorkspaceExportRequest",
    "WorkspaceImportRequest",
]


def _require_identifier(value: object, name: str) -> None:
    if not isinstance(value, str):
        raise TypeError(f"{name} must be a string")
    if not value:
        raise ValueError(f"{name} must not be empty")


def _require_type(value: object, expected: type, name: str) -> None:
    if not isinstance(value, expected):
        raise TypeError(f"{name} must be a {expected.__name__}")


def _require_bool(value: object, name: str) -> None:
    if not isinstance(value, bool):
        raise TypeError(f"{name} must be a bool")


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

    def __post_init__(self) -> None:
        _require_type(self.kind, str, "kind")
        _require_type(self.name, str, "name")
        for value, name in ((self.identifier, "identifier"), (self.owner_id, "owner_id")):
            if value is not None and not isinstance(value, str):
                raise TypeError(f"{name} must be a string or None")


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

    def resource_token(self, resource: RecoveryResource, /) -> str:
        """Derive a distinct token for a named resource in this allocation.

        Only ``resource.kind`` and ``resource.name`` contribute; the token must be
        derivable before the backend assigns an identifier.
        """
        _require_type(resource, RecoveryResource, "resource")
        message = f"{resource.kind}\0{resource.name}".encode()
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


@dataclass(frozen=True, slots=True)
class PreparationRequest:
    """Policy and instance identity for :meth:`Backend.prepare`."""

    policy: SandboxPolicy
    sandbox_id: str

    def __post_init__(self) -> None:
        _require_type(self.policy, SandboxPolicy, "policy")
        _require_identifier(self.sandbox_id, "sandbox_id")


@dataclass(frozen=True, slots=True)
class RecoverablePreparationRequest:
    """Policy, instance identity and journal context for durable preparation."""

    policy: SandboxPolicy
    sandbox_id: str
    recovery: RecoveryContext

    def __post_init__(self) -> None:
        _require_type(self.policy, SandboxPolicy, "policy")
        _require_identifier(self.sandbox_id, "sandbox_id")
        _require_type(self.recovery, RecoveryContext, "recovery")

    def preparation(self) -> PreparationRequest:
        """Return the equivalent non-recoverable preparation request."""
        return PreparationRequest(self.policy, self.sandbox_id)


@dataclass(frozen=True, slots=True)
class ReconciliationRequest:
    """Lost instance identity and the termination policy for its boundaries."""

    sandbox_id: str
    policy: TerminationPolicy

    def __post_init__(self) -> None:
        _require_identifier(self.sandbox_id, "sandbox_id")
        _require_type(self.policy, TerminationPolicy, "policy")


@dataclass(frozen=True, slots=True)
class RecoverableReconciliationRequest:
    """Lost instance identity, termination policy and its durable evidence.

    ``recovery`` is ``None`` when the journal recorded the allocation but no
    backend evidence; implementations must then prove that nothing remains.
    """

    sandbox_id: str
    policy: TerminationPolicy
    recovery: RecoveryState | None

    def __post_init__(self) -> None:
        _require_identifier(self.sandbox_id, "sandbox_id")
        _require_type(self.policy, TerminationPolicy, "policy")
        if self.recovery is not None:
            _require_type(self.recovery, RecoveryState, "recovery")


@dataclass(frozen=True, slots=True)
class BoundaryCreationRequest:
    """Execution to allocate an unstarted boundary for, and its registration callback.

    Attributes:
        execution: The execution to prepare.
        sandbox_id: Owning sandbox instance.
        execution_id: Owning execution.
        register: Hands the boundary to the runtime; call it as soon as the backend
            may have accepted the allocation.
    """

    execution: ExecutionRequest
    sandbox_id: str
    execution_id: str
    register: Callable[[Boundary], None] = field(repr=False)

    def __post_init__(self) -> None:
        _require_type(self.execution, ExecutionRequest, "execution")
        _require_identifier(self.sandbox_id, "sandbox_id")
        _require_identifier(self.execution_id, "execution_id")
        if not callable(self.register):
            raise TypeError("register must be callable")


@dataclass(frozen=True, slots=True)
class BoundaryRestoreRequest:
    """Verified checkpoint to allocate a boundary from, and its registration callback.

    With ``keep_connections`` the established TCP connections captured in the
    checkpoint must be restored open.
    """

    source: Path
    sandbox_id: str
    execution_id: str
    register: Callable[[Boundary], None] = field(repr=False)
    keep_connections: bool = False

    def __post_init__(self) -> None:
        _require_type(self.source, Path, "source")
        _require_identifier(self.sandbox_id, "sandbox_id")
        _require_identifier(self.execution_id, "execution_id")
        if not callable(self.register):
            raise TypeError("register must be callable")
        _require_bool(self.keep_connections, "keep_connections")


@dataclass(frozen=True, slots=True)
class BoundaryStartRequest:
    """Registered boundary to start and the execution it runs."""

    boundary: Boundary
    execution: ExecutionRequest

    def __post_init__(self) -> None:
        _require_type(self.boundary, Boundary, "boundary")
        _require_type(self.execution, ExecutionRequest, "execution")


@dataclass(frozen=True, slots=True)
class ExitCodeRequest:
    """Exited boundary and the exit code its attached client reported."""

    boundary: Boundary
    client_exit_code: int

    def __post_init__(self) -> None:
        _require_type(self.boundary, Boundary, "boundary")
        if type(self.client_exit_code) is not int:
            raise TypeError("client_exit_code must be an int")


@dataclass(frozen=True, slots=True)
class BoundaryTerminationRequest:
    """Boundary to terminate, its policy and the event that requests forcing."""

    boundary: Boundary
    policy: TerminationPolicy
    force_requested: asyncio.Event = field(repr=False)

    def __post_init__(self) -> None:
        _require_type(self.boundary, Boundary, "boundary")
        _require_type(self.policy, TerminationPolicy, "policy")
        _require_type(self.force_requested, asyncio.Event, "force_requested")


@dataclass(frozen=True, slots=True)
class BoundaryCheckpointRequest:
    """Running boundary, archive destination and whether it keeps running."""

    boundary: Boundary
    destination: Path
    leave_running: bool = True

    def __post_init__(self) -> None:
        _require_type(self.boundary, Boundary, "boundary")
        _require_type(self.destination, Path, "destination")
        _require_bool(self.leave_running, "leave_running")


@dataclass(frozen=True, slots=True)
class BoundarySnapshotRequest:
    """Running boundary and the root-filesystem archive destination."""

    boundary: Boundary
    destination: Path

    def __post_init__(self) -> None:
        _require_type(self.boundary, Boundary, "boundary")
        _require_type(self.destination, Path, "destination")


@dataclass(frozen=True, slots=True)
class WorkspaceExportRequest:
    """Destination for :meth:`BackendSession.export_workspace`.

    Attributes:
        destination: A new file, in runtime-owned staging, to write the tar archive to.
    """

    destination: Path

    def __post_init__(self) -> None:
        _require_type(self.destination, Path, "destination")


@dataclass(frozen=True, slots=True)
class WorkspaceImportRequest:
    """Validated workspace archive for :meth:`BackendSession.import_workspace`.

    Attributes:
        source: A tar archive the runtime has verified and validated.
    """

    source: Path

    def __post_init__(self) -> None:
        _require_type(self.source, Path, "source")


@dataclass(frozen=True, slots=True)
class RootImportRequest:
    """Validated root-filesystem archive for :meth:`BackendSession.import_root`.

    Attributes:
        source: A root-filesystem tar archive the runtime has verified and validated.
    """

    source: Path

    def __post_init__(self) -> None:
        _require_type(self.source, Path, "source")


@dataclass(frozen=True, slots=True)
class RestoreEnvironmentRequest:
    """Recorded checkpoint environment for :meth:`BackendSession.check_restore_environment`.

    Attributes:
        recorded: The signed environment from the checkpoint manifest, copied into a
            read-only mapping. Empty for checkpoints that recorded none.

    Raises:
        TypeError: If ``recorded`` is not a mapping of strings to strings.
    """

    recorded: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))

    def __post_init__(self) -> None:
        if not isinstance(self.recorded, Mapping):
            raise TypeError("recorded must be a mapping")
        copied = dict(self.recorded)
        if not all(isinstance(k, str) and isinstance(v, str) for k, v in copied.items()):
            raise TypeError("recorded must map strings to strings")
        object.__setattr__(self, "recorded", MappingProxyType(copied))


class BackendSession(ExtensionPoint):
    """Trusted, cancellation-safe handoff of registered resources to the runtime.

    Creation must register accepted allocations or report uncertain ownership,
    including on cancellation. A failed or cancelled start must reap any local client
    not returned to the caller; the runtime terminates the registered boundary.
    Sessions own instance-wide resources (aggregate budgets, workspaces) and
    release them in :meth:`close`. Failed cleanup must retain its identity and
    be safe to retry; a successful close must be idempotent.

    Optional features fail closed with :class:`~isolattice.SandboxCapabilityError`
    unless a subclass overrides them. Contract version 5 passes one request object
    to the workspace, root-filesystem and restore-environment hooks; operations on a
    registered boundary receive its runtime-owned :class:`Boundary` handle.

    Attributes:
        backend_name: Stable backend name recorded in artifact manifests and events.
    """

    backend_name: str
    contract_version = 5

    def recovery_boundary_kind(self) -> str:
        """Return the backend resource type used for a recorded execution boundary."""
        return "boundary"

    @property
    def workspace_path(self) -> str | None:
        """Path of the persistent instance workspace as seen by workloads."""
        return None

    @abstractmethod
    async def create_boundary(self, request: BoundaryCreationRequest, /) -> Boundary:
        """Allocate an unstarted boundary and register it before returning.

        Call ``request.register`` as soon as the backend may have accepted the
        allocation.

        Returns:
            The registered boundary.
        """

    @abstractmethod
    async def start_boundary(self, request: BoundaryStartRequest, /) -> asyncio.subprocess.Process:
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
    async def exit_code(self, request: ExitCodeRequest, /) -> int:
        """Return the workload's authoritative exit code."""

    @abstractmethod
    async def terminate(self, request: BoundaryTerminationRequest, /) -> TerminationReport:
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

    async def export_workspace(self, request: WorkspaceExportRequest, /) -> None:
        """Write the quiesced workspace to ``request.destination`` as an uncompressed tar.

        Raises:
            SandboxCapabilityError: The session has no workspace.
        """
        raise SandboxCapabilityError("this backend session has no workspace to snapshot")

    async def import_workspace(self, request: WorkspaceImportRequest, /) -> None:
        """Populate the empty workspace from the validated tar ``request.source``.

        Raises:
            SandboxCapabilityError: The session has no workspace.
        """
        raise SandboxCapabilityError("this backend session has no workspace to restore")

    async def checkpoint(self, request: BoundaryCheckpointRequest, /) -> None:
        """Checkpoint a running boundary to ``request.destination``.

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

    async def check_restore_environment(self, request: RestoreEnvironmentRequest, /) -> None:
        """Refuse a checkpoint whose recorded environment this session cannot restore.

        ``request.recorded`` is empty for checkpoints published before environments were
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

    async def restore_boundary(self, request: BoundaryRestoreRequest, /) -> Boundary:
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

    async def snapshot_boundary(self, request: BoundarySnapshotRequest, /) -> None:
        """Write a quiesced root-filesystem tar of a running boundary, leaving it running.

        Raises:
            SandboxCapabilityError: The session does not support container snapshots.
        """
        raise SandboxCapabilityError("this backend session does not support container snapshots")

    async def import_root(self, request: RootImportRequest, /) -> None:
        """Run this session's executions from the validated root filesystem ``request.source``.

        Raises:
            SandboxCapabilityError: The session does not support container snapshots.
        """
        raise SandboxCapabilityError("this backend session does not support container snapshots")


class Backend(ExtensionPoint):
    """Discovers its capabilities and prepares policy-enforcing sessions."""

    contract_version = 4

    @abstractmethod
    async def discover(self) -> BackendReport:
        """Return verified capability evidence for this backend's current host."""

    @abstractmethod
    async def prepare(self, request: PreparationRequest, /) -> BackendSession:
        """Validate ``request.policy`` and prepare a session that enforces it.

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
        self, request: RecoverablePreparationRequest, /
    ) -> BackendSession:
        """Prepare a remotely journaled session.

        Backends that support durable recovery override this method. They record
        an ``-intent`` resource before requesting each allocation and its confirmed
        identity as soon as the request returns, before any further preparation
        work. The default permits normal execution but does not enable automatic
        crash recovery.
        """
        return await self.prepare(request.preparation())

    async def reconcile_recoverable(
        self, request: RecoverableReconciliationRequest, /
    ) -> tuple[TerminationReport, ...]:
        """Reconcile a lost session using its original durable evidence.

        ``request.recovery`` may describe an interrupted preparation (``ready`` is false).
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

    async def reconcile(self, request: ReconciliationRequest, /) -> tuple[TerminationReport, ...]:
        """Terminate and release every resource still owned by a lost session.

        A backend may implement this only when it can independently prove original
        resource identity without a saved session. Names and mutable labels are not
        sufficient evidence. Backends unable to prove identity must refuse.
        Remote servers use :meth:`reconcile_recoverable` with durable evidence.

        ``request.sandbox_id`` is the 32-character lowercase hexadecimal ID passed
        to :meth:`prepare` for the lost session; ``request.policy`` bounds the
        termination of each owned boundary.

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
