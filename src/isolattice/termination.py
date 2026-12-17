"""Bounded, verified termination of one authoritative backend boundary.

Backends implement :class:`TerminationDriver` for their boundary and delegate the
stop, observe, escalate and release sequence to :func:`terminate_boundary`.
"""

from __future__ import annotations

import asyncio
import contextlib
from abc import abstractmethod
from dataclasses import dataclass, field
from enum import StrEnum
from typing import ClassVar, Literal

from .contracts import ExtensionPoint
from .errors import SandboxBackendError, TerminationVerificationError
from .models import TerminationPolicy, TerminationReport

__all__ = [
    "BoundaryState",
    "DriverTerminationRequest",
    "Observation",
    "TerminationDriver",
    "TerminationProgress",
    "TerminationSignalRequest",
    "terminate_boundary",
]

_MAX_DIAGNOSTIC_ENTRIES = 64
_MAX_DIAGNOSTIC_LENGTH = 4096
_TRUNCATED_NOTE = "...[truncated]"


class BoundaryState(StrEnum):
    """Backend-reported state of one boundary."""

    CREATED = "created"
    RUNNING = "running"
    EXITED = "exited"
    ABSENT = "absent"
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class Observation:
    """One observation of a boundary's state.

    Attributes:
        state: The observed state; ``UNKNOWN`` never counts as terminated.
        exit_code: The workload exit code, when the backend reports it.
        detail: A report note. Backends must exclude secrets and workload data.
    """

    state: BoundaryState
    exit_code: int | None = None
    detail: str = ""


@dataclass(slots=True)
class TerminationProgress:
    """Retain acknowledged release operations for one immutable boundary identity.

    The trusted backend must keep this object with the boundary across retries.
    An acknowledgement is not itself proof of release; a subsequent existence
    check is still required.
    """

    boundary_id: str
    removal_acknowledged: bool = field(default=False, init=False)
    stop_released: bool = field(default=False, init=False)


def _require_terminated(report: object, boundary_id: str) -> TerminationReport:
    if not isinstance(report, TerminationReport):
        raise SandboxBackendError("execution completed without a verified termination report")
    if (
        report.boundary_id != boundary_id
        or report.state != "terminated"
        or report.resources_released is not True
    ):
        raise TerminationVerificationError(
            "backend did not verify termination and release of the owned boundary", report
        )
    return report


@dataclass(frozen=True, slots=True)
class TerminationSignalRequest:
    """A stop request for :meth:`TerminationDriver.signal`.

    Attributes:
        force: Request a forced kill instead of a graceful stop.

    Raises:
        TypeError: If ``force`` is not a ``bool``.
    """

    force: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.force, bool):
            raise TypeError("force must be a bool")


class TerminationDriver(ExtensionPoint):
    """Identity-bound control of one boundary.

    Contract version 3 passes one :class:`TerminationSignalRequest` to ``signal``.

    Attributes:
        boundary_id: Immutable identity of the controlled boundary.
        start_requested: Whether a start was requested, so a ``CREATED`` boundary
            must be removed to prevent a delayed start.
        signal_releases: Whether an acknowledged stop request also deletes the
            boundary (for example a Kubernetes Pod deletion), so a later ``ABSENT``
            observation is followed by an idempotent :meth:`remove` and an
            :meth:`exists` check instead of being treated as an unexplained
            disappearance.
    """

    contract_version: ClassVar[int] = 3

    boundary_id: str
    start_requested: bool
    signal_releases: bool = False

    @abstractmethod
    async def observe(self) -> Observation:
        """Return the boundary's current state by its immutable identity."""

    @abstractmethod
    async def signal(self, request: TerminationSignalRequest, /) -> None:
        """Request a graceful stop, or a forced kill when ``request.force`` is true."""

    @abstractmethod
    async def remove(self) -> None:
        """Idempotently release the boundary's backend resources."""

    @abstractmethod
    async def exists(self) -> bool:
        """Return whether the boundary still exists after removal."""


@dataclass(frozen=True, slots=True)
class DriverTerminationRequest:
    """Inputs of :func:`terminate_boundary`.

    Attributes:
        driver: Control of the boundary.
        policy: Graceful, forced and total deadlines and retry budget.
        force_requested: Set to skip or cut short the graceful phase.
        progress: A trusted, identity-bound record retained across cleanup retries;
            it must belong to ``driver.boundary_id``.
    """

    driver: TerminationDriver
    policy: TerminationPolicy
    force_requested: asyncio.Event = field(repr=False)
    progress: TerminationProgress | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.driver, TerminationDriver):
            raise TypeError("driver must be a TerminationDriver")
        if not isinstance(self.policy, TerminationPolicy):
            raise TypeError("policy must be a TerminationPolicy")
        if not isinstance(self.force_requested, asyncio.Event):
            raise TypeError("force_requested must be an asyncio.Event")
        if self.progress is not None:
            if not isinstance(self.progress, TerminationProgress):
                raise TypeError("progress must be a TerminationProgress or None")
            if self.progress.boundary_id != self.driver.boundary_id:
                raise ValueError("termination progress belongs to a different boundary")


async def terminate_boundary(request: DriverTerminationRequest, /) -> TerminationReport:
    """Stop, observe twice, and release one immutable backend boundary.

    Returns:
        A report of a verified-empty, released boundary.

    Raises:
        TerminationVerificationError: Emptiness or release could not be verified
            within the policy; the report records ``non_empty`` or ``unknown``.
    """
    if not isinstance(request, DriverTerminationRequest):
        raise TypeError("request must be a DriverTerminationRequest")
    driver, policy, force_requested = request.driver, request.policy, request.force_requested
    progress = (
        request.progress
        if request.progress is not None
        else TerminationProgress(driver.boundary_id)
    )
    attempts = 0
    observations = 0
    last = [BoundaryState.UNKNOWN]
    notes: list[str] = []
    failures: list[SandboxBackendError] = []
    omitted_notes = [0]

    def note(message: str) -> None:
        if len(notes) < _MAX_DIAGNOSTIC_ENTRIES - 1:
            if len(message) > _MAX_DIAGNOSTIC_LENGTH:
                message = message[: _MAX_DIAGNOSTIC_LENGTH - len(_TRUNCATED_NOTE)] + _TRUNCATED_NOTE
            notes.append(message)
        else:
            omitted_notes[0] += 1

    def record_failure(action: str, error: SandboxBackendError) -> None:
        if len(failures) < _MAX_DIAGNOSTIC_ENTRIES:
            failures.append(error)
        note(f"backend {action} failed ({type(error).__name__})")

    def report(
        state: Literal["terminated", "non_empty", "unknown"], released: bool = False
    ) -> TerminationReport:
        recorded = list(notes)
        if omitted_notes[0]:
            recorded.append(f"{omitted_notes[0]} additional termination notes omitted")
        return TerminationReport(
            boundary_id=driver.boundary_id,
            attempts=attempts,
            observations=observations,
            state=state,
            resources_released=released,
            notes=tuple(recorded),
        )

    async def observe() -> Observation:
        nonlocal observations
        observations += 1
        try:
            result = await driver.observe()
        except SandboxBackendError as error:
            record_failure("observation", error)
            result = Observation(BoundaryState.UNKNOWN)
        last[0] = result.state
        if result.detail:
            note(result.detail)
        return result

    async def send_signal(*, force: bool) -> None:
        try:
            await driver.signal(TerminationSignalRequest(force=force))
        except SandboxBackendError as error:
            record_failure("signal", error)
            return
        progress.stop_released |= driver.signal_releases

    async def wait_for_exit(seconds: float, *, interruptible: bool) -> Observation:
        end = asyncio.get_running_loop().time() + seconds
        current = await observe()
        while current.state is BoundaryState.RUNNING:
            remaining = end - asyncio.get_running_loop().time()
            if remaining <= 0 or (interruptible and force_requested.is_set()):
                break
            delay = min(policy.verification_interval, remaining)
            if interruptible:
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(force_requested.wait(), delay)
            else:
                await asyncio.sleep(delay)
            current = await observe()
        return current

    async def release(*, boundary_present: bool = False) -> bool:
        if not progress.removal_acknowledged or boundary_present:
            try:
                await driver.remove()
            except SandboxBackendError as error:
                record_failure("removal", error)
                return False
            progress.removal_acknowledged = True
        try:
            present = await driver.exists()
        except SandboxBackendError as error:
            record_failure("existence check", error)
            last[0] = BoundaryState.UNKNOWN
            return False
        if type(present) is not bool:
            note("backend returned an invalid boundary existence result")
            last[0] = BoundaryState.UNKNOWN
            return False
        if present:
            note("boundary still exists after the backend acknowledged removal")
            last[0] = BoundaryState.UNKNOWN
            return False
        return True

    try:
        async with asyncio.timeout(policy.total_timeout):
            for attempt in range(1, policy.attempts + 1):
                attempts = attempt
                current = await observe()
                if current.state is BoundaryState.ABSENT and (
                    progress.removal_acknowledged or progress.stop_released
                ):
                    if await release():
                        return report("terminated", True)
                elif current.state is BoundaryState.CREATED and driver.start_requested:
                    # A non-forced removal atomically prevents a delayed start by immutable ID.
                    if await release(boundary_present=True):
                        return report("terminated", True)
                else:
                    if current.state is BoundaryState.RUNNING:
                        if not force_requested.is_set():
                            await send_signal(force=False)
                            current = await wait_for_exit(
                                policy.graceful_timeout, interruptible=True
                            )
                        if current.state is BoundaryState.RUNNING:
                            await send_signal(force=True)
                            current = await wait_for_exit(policy.force_timeout, interruptible=False)
                    if (
                        current.state is BoundaryState.ABSENT
                        and progress.stop_released
                        and await release()
                    ):
                        return report("terminated", True)
                    if current.state in (BoundaryState.CREATED, BoundaryState.EXITED):
                        await asyncio.sleep(policy.verification_interval)
                        again = await observe()
                        if again.state is current.state and await release(boundary_present=True):
                            return report("terminated", True)
                if attempt < policy.attempts:
                    await asyncio.sleep(policy.retry_delay)
    except TimeoutError as error:
        causes: list[Exception] = [*failures, error]
        cause = causes[0] if len(causes) == 1 else ExceptionGroup("termination failures", causes)
        raise TerminationVerificationError(
            "termination exceeded its total deadline; boundary state is unknown",
            report("unknown"),
        ) from cause

    state: Literal["non_empty", "unknown"] = (
        "non_empty" if last[0] is BoundaryState.RUNNING else "unknown"
    )
    failure = TerminationVerificationError(
        "termination could not verify an empty boundary and resource release",
        report(state),
    )
    if failures:
        cause = (
            failures[0]
            if len(failures) == 1
            else ExceptionGroup("termination backend failures", failures)
        )
        raise failure from cause
    raise failure
