"""Bounded instance pools and restart supervision built on verified termination."""

from __future__ import annotations

import asyncio
import math
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Self

from ._async import raise_combined, settle
from .errors import SandboxStateError, SandboxTimeoutError
from .events import EventKind
from .models import (
    ExecutionRequest,
    ExecutionResult,
    SandboxCreateRequest,
    SandboxPolicy,
    TerminationReport,
)
from .runtime import Sandbox, SandboxInstance

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Iterable
    from types import TracebackType

MAX_POOL_SIZE = 1024
MAX_RESTARTS = 1000


def _healthy(instance: SandboxInstance) -> bool:
    return (
        instance._state == "ready"
        and not instance._cleanup_failures
        and not instance._unobserved
        and instance.pending_late_cleanups == 0
    )


def _verified(report: TerminationReport | None) -> bool:
    return report is not None and report.state == "terminated" and report.resources_released


@dataclass(frozen=True, slots=True)
class SandboxPoolConfiguration:
    """Immutable configuration for a :class:`SandboxPool`.

    Attributes:
        sandbox: The owner that creates and tracks the pool's instances.
        size: Number of instances, from 1 to ``MAX_POOL_SIZE``.
        policy: Policy for every instance; ``None`` uses ``SandboxPolicy()``.
        max_pending: Callers allowed to wait for an idle instance before
            ``run()`` raises ``SandboxStateError``.

    Raises:
        TypeError: If ``sandbox`` or ``policy`` has the wrong type.
        ValueError: If ``size`` or ``max_pending`` is out of range.
    """

    sandbox: Sandbox
    size: int
    policy: SandboxPolicy | None = None
    max_pending: int = 1024

    def __post_init__(self) -> None:
        if not isinstance(self.sandbox, Sandbox):
            raise TypeError("sandbox must be a Sandbox")
        if type(self.size) is not int or not 1 <= self.size <= MAX_POOL_SIZE:
            raise ValueError(f"size must be an integer from 1 to {MAX_POOL_SIZE}")
        if type(self.max_pending) is not int or self.max_pending < 0:
            raise ValueError("max_pending must be a non-negative integer")
        if self.policy is not None and not isinstance(self.policy, SandboxPolicy):
            raise TypeError("policy must be a SandboxPolicy")


class SandboxPool:
    """A fixed set of instances, each running at most one execution at a time.

    The pool is the sandboxed counterpart of a process pool: callers submit
    requests, each request runs in its own verified boundary inside an idle
    instance, and at most ``max_pending`` callers wait for an instance. An instance
    that reports a cleanup failure, an uncertain termination or a pending late
    cleanup is never reused: the pool closes it and creates a replacement. Instances
    with ``workspace=True`` keep their workspace between the requests they serve.

    Use the pool as an async context manager, or call ``open()`` and ``close()``.
    The pool does not own ``sandbox``; closing the sandbox also stops the pool's
    instances.
    """

    def __init__(self, configuration: SandboxPoolConfiguration, /) -> None:
        """Configure a pool; no instance exists until ``open()``.

        Args:
            configuration: The owner, size, policy and waiter bound for the pool.

        Raises:
            TypeError: If ``configuration`` is not a ``SandboxPoolConfiguration``.
        """
        if not isinstance(configuration, SandboxPoolConfiguration):
            raise TypeError("configuration must be a SandboxPoolConfiguration")
        self._sandbox = configuration.sandbox
        self._policy = configuration.policy
        self.size = configuration.size
        self.max_pending = configuration.max_pending
        self._idle: asyncio.Queue[SandboxInstance | None] = asyncio.Queue()
        self._instances: set[SandboxInstance] = set()
        self._failures: list[BaseException] = []
        self._waiting = 0
        self._state = "new"
        self._lock = asyncio.Lock()
        self._close_task: asyncio.Task[None] | None = None

    @property
    def state(self) -> str:
        """``new``, ``opening``, ``open``, ``closing``, ``closed`` or ``failed``."""
        return self._state

    @property
    def instances(self) -> int:
        """Instances the pool currently tracks, idle or serving a request."""
        return len(self._instances)

    async def __aenter__(self) -> Self:
        await self.open()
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
            raise_combined("pool body and cleanup failed", exc, cleanup)

    async def open(self) -> None:
        """Create every instance; on any failure close the created ones and raise.

        Raises:
            SandboxStateError: If the pool was already opened.
        """
        async with self._lock:
            if self._state != "new":
                raise SandboxStateError("pool was already opened")
            self._state = "opening"
        tasks = [
            asyncio.create_task(self._sandbox.create(SandboxCreateRequest(policy=self._policy)))
            for _ in range(self.size)
        ]
        outcomes = [await settle(task) for task in tasks]
        created = [outcome.value for outcome in outcomes if outcome.value is not None]
        errors: list[BaseException] = [
            outcome.error for outcome in outcomes if outcome.error is not None
        ]
        interrupted = next(
            (outcome.interrupted for outcome in outcomes if outcome.interrupted is not None),
            None,
        )
        if errors or interrupted is not None:
            self._state = "failed"
            for instance in created:
                close = await settle(asyncio.create_task(instance.close()))
                if close.error is not None:
                    errors.append(close.error)
            raise_combined("pool creation failed", interrupted, *errors)
        for instance in created:
            self._instances.add(instance)
            self._idle.put_nowait(instance)
        self._state = "open"

    @asynccontextmanager
    async def _lease(self) -> AsyncGenerator[SandboxInstance]:
        if self._state != "open":
            raise SandboxStateError("pool is not open")
        if self._idle.empty() and self._waiting >= self.max_pending:
            raise SandboxStateError("pool wait queue is full")
        self._waiting += 1
        try:
            instance = await self._idle.get()
        finally:
            self._waiting -= 1
        if instance is None:
            # Wake the next waiter too: the pool closed or lost every instance.
            self._idle.put_nowait(None)
            raise SandboxStateError("pool is closed or has no healthy instance")
        if self._state != "open":
            self._idle.put_nowait(instance)
            raise SandboxStateError("pool is not open")
        try:
            yield instance
        finally:
            await self._return(instance)

    async def _return(self, instance: SandboxInstance) -> None:
        if self._state != "open":
            # close() owns every tracked instance once the pool leaves ``open``.
            return
        if _healthy(instance):
            self._idle.put_nowait(instance)
            return
        self._instances.discard(instance)
        retired = await settle(asyncio.create_task(instance.close()))
        if retired.error is not None:
            self._failures.append(retired.error)
        replacement = await settle(
            asyncio.create_task(self._sandbox.create(SandboxCreateRequest(policy=self._policy)))
        )
        if replacement.value is not None:
            self._instances.add(replacement.value)
            if self._state == "open":
                self._idle.put_nowait(replacement.value)
        elif replacement.error is not None:
            self._failures.append(replacement.error)
            if not self._instances and self._state == "open":
                self._state = "failed"
                self._idle.put_nowait(None)
        interrupted = retired.interrupted or replacement.interrupted
        if interrupted is not None:
            raise interrupted

    async def run(self, request: ExecutionRequest) -> ExecutionResult:
        """Run ``request`` on the next idle instance and return its result.

        Raises:
            TypeError: If ``request`` is not an ``ExecutionRequest``.
            SandboxStateError: If the pool is not open or its wait queue is full.
        """
        if not isinstance(request, ExecutionRequest):
            raise TypeError("request must be an ExecutionRequest")
        async with self._lease() as instance:
            return await instance.run(request)

    async def map(self, requests: Iterable[ExecutionRequest]) -> tuple[ExecutionResult, ...]:
        """Run every request with at most ``size`` in flight; results keep input order.

        A nonzero exit code is a result. If any request raises, the remaining ones
        are cancelled with verified cleanup and an ``ExceptionGroup`` is raised.
        """
        batch = tuple(requests)
        for request in batch:
            if not isinstance(request, ExecutionRequest):
                raise TypeError("requests must contain only ExecutionRequest objects")
        gate = asyncio.Semaphore(self.size)

        async def one(request: ExecutionRequest) -> ExecutionResult:
            async with gate:
                return await self.run(request)

        async with asyncio.TaskGroup() as group:
            tasks = [group.create_task(one(request)) for request in batch]
        return tuple(task.result() for task in tasks)

    async def _close(self) -> None:
        self._idle.put_nowait(None)
        tasks = [asyncio.create_task(instance.close()) for instance in tuple(self._instances)]
        failures = list(self._failures)
        for task in tasks:
            outcome = await settle(task)
            if outcome.error is not None:
                failures.append(outcome.error)
        self._instances.clear()
        if failures:
            self._state = "failed"
            raise BaseExceptionGroup("sandbox pool cleanup failed", failures)
        self._state = "closed"

    async def close(self) -> None:
        """Stop every instance, including ones serving a request, and verify cleanup.

        Raises:
            BaseExceptionGroup: Every instance cleanup failure, including failures
                of instances retired while the pool was open.
        """
        async with self._lock:
            if self._close_task is None:
                self._state = "closing"
                self._close_task = asyncio.create_task(self._close())
            task = self._close_task
        outcome = await settle(task)
        raise_combined("sandbox pool close cancelled or failed", outcome.interrupted, outcome.error)


@dataclass(frozen=True, slots=True)
class RestartPolicy:
    """When and how often ``run_supervised`` restarts a workload.

    A restart happens only after the previous attempt's boundary was verified
    terminated and its resources released; an uncertain termination or cleanup
    failure is raised instead. Delays grow exponentially from ``initial_delay``
    by ``multiplier`` up to ``max_delay``.

    Attributes:
        max_restarts: Restarts after the first attempt, from 0 to ``MAX_RESTARTS``.
        initial_delay: Seconds before the first restart.
        max_delay: Upper bound on any delay.
        multiplier: Growth factor of successive delays, at least 1.
        restart_exit_codes: Exit codes that trigger a restart; ``None`` restarts on
            any nonzero exit code. Zero is never a restart reason.
        restart_on_timeout: Whether a verified ``SandboxTimeoutError`` restarts.
    """

    max_restarts: int = 3
    initial_delay: float = 0.5
    max_delay: float = 30.0
    multiplier: float = 2.0
    restart_exit_codes: frozenset[int] | None = None
    restart_on_timeout: bool = True

    def __post_init__(self) -> None:
        if type(self.max_restarts) is not int or not 0 <= self.max_restarts <= MAX_RESTARTS:
            raise ValueError(f"max_restarts must be an integer from 0 to {MAX_RESTARTS}")
        for name in ("initial_delay", "max_delay", "multiplier"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int | float):
                raise TypeError(f"{name} must be a number")
            if not math.isfinite(value) or value < 0:
                raise ValueError(f"{name} must be finite and non-negative")
        if self.multiplier < 1:
            raise ValueError("multiplier must be at least 1")
        if self.max_delay < self.initial_delay:
            raise ValueError("max_delay must be at least initial_delay")
        codes = self.restart_exit_codes
        if codes is not None:
            if not isinstance(codes, frozenset) or not codes:
                raise TypeError("restart_exit_codes must be a non-empty frozenset or None")
            if any(type(code) is not int or code == 0 for code in codes):
                raise ValueError("restart_exit_codes must contain nonzero integers")
        if type(self.restart_on_timeout) is not bool:
            raise TypeError("restart_on_timeout must be a bool")

    def delay(self, restart: int) -> float:
        """Seconds to wait before restart number ``restart`` (starting at 1)."""
        if type(restart) is not int or restart < 1:
            raise ValueError("restart must be a positive integer")
        try:
            value = self.initial_delay * self.multiplier ** (restart - 1)
        except OverflowError:
            return self.max_delay
        return min(self.max_delay, value)

    def restarts_exit_code(self, exit_code: int) -> bool:
        """Whether a workload that exited with ``exit_code`` should be restarted."""
        if exit_code == 0:
            return False
        return self.restart_exit_codes is None or exit_code in self.restart_exit_codes


@dataclass(frozen=True, slots=True)
class FailedAttempt:
    """A supervised attempt that was restarted after verified cleanup.

    Attributes:
        exit_code: The attempt's exit code, or ``None`` when it timed out.
        termination: The verified termination report of its boundary.
    """

    exit_code: int | None
    termination: TerminationReport

    @property
    def timed_out(self) -> bool:
        """Whether the attempt exceeded its deadline."""
        return self.exit_code is None


@dataclass(frozen=True, slots=True)
class SupervisedResult:
    """Outcome of ``run_supervised``.

    Attributes:
        result: The final attempt's result; its exit code is nonzero when restarts
            were exhausted or the exit code is not a restart reason.
        restarts: Every earlier attempt, oldest first.
    """

    result: ExecutionResult
    restarts: tuple[FailedAttempt, ...]


@asynccontextmanager
async def _lease(runner: SandboxInstance | SandboxPool) -> AsyncGenerator[SandboxInstance]:
    if isinstance(runner, SandboxPool):
        async with runner._lease() as instance:
            yield instance
    else:
        yield runner


@dataclass(frozen=True, slots=True)
class SupervisedExecutionRequest:
    """An execution, its runner and its optional restart policy."""

    runner: SandboxInstance | SandboxPool
    execution: ExecutionRequest
    restart: RestartPolicy | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.runner, SandboxInstance | SandboxPool):
            raise TypeError("runner must be a SandboxInstance or SandboxPool")
        if not isinstance(self.execution, ExecutionRequest):
            raise TypeError("execution must be an ExecutionRequest")
        if self.restart is not None and not isinstance(self.restart, RestartPolicy):
            raise TypeError("restart must be a RestartPolicy or None")


async def run_supervised(request: SupervisedExecutionRequest) -> SupervisedResult:
    """Run ``request`` and restart it in a fresh boundary while ``restart`` allows.

    Each attempt is an ordinary ``run()``: a new boundary whose termination is
    verified before the next attempt starts. With a pool, every attempt leases an
    instance, so an attempt that left its instance unhealthy continues on a
    replacement. An ``EXECUTION_RESTARTING`` event precedes each restart.

    Args:
        request: The instance or pool, the unchanged execution for each attempt,
            and an optional restart policy (defaults to ``RestartPolicy()``).

    Returns:
        The final result and the restarted attempts.

    Raises:
        SandboxTimeoutError: The last attempt timed out and was not restarted.
        BaseException: Any other execution or cleanup failure, never restarted.
    """
    if not isinstance(request, SupervisedExecutionRequest):
        raise TypeError("request must be a SupervisedExecutionRequest")
    runner = request.runner
    selected = request.restart if request.restart is not None else RestartPolicy()
    failed: list[FailedAttempt] = []
    while True:
        async with _lease(runner) as instance:
            budget = len(failed) < selected.max_restarts
            try:
                result = await instance.run(request.execution)
            except SandboxTimeoutError as error:
                report = error.report
                if not (
                    selected.restart_on_timeout
                    and budget
                    and report is not None
                    and _verified(report)
                    and (isinstance(runner, SandboxPool) or _healthy(instance))
                ):
                    raise
                attempt = FailedAttempt(None, report)
                execution_id: str | None = None
            else:
                if not (
                    selected.restarts_exit_code(result.exit_code)
                    and budget
                    and _verified(result.termination)
                    and (isinstance(runner, SandboxPool) or _healthy(instance))
                ):
                    return SupervisedResult(result, tuple(failed))
                attempt = FailedAttempt(result.exit_code, result.termination)
                execution_id = result.execution_id
            failed.append(attempt)
            delay = selected.delay(len(failed))
            instance._emit(
                EventKind.EXECUTION_RESTARTING,
                execution_id,
                restart=len(failed),
                exit_code=attempt.exit_code,
                timed_out=attempt.timed_out,
                delay_ms=round(delay * 1000),
            )
        await asyncio.sleep(delay)
