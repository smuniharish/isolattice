"""Parent-shutdown signals and lifecycle race safety.

These are contract tests with a test-double backend: they prove the runtime's
ownership and cleanup ordering, not any platform's isolation.
"""

import asyncio
import contextlib
import signal
import sys
import threading

import pytest
from hypothesis import HealthCheck, event, given, settings
from hypothesis import strategies as st

from isolattice import (
    CancellationRequest,
    Sandbox,
    SandboxConfiguration,
    SandboxCreateRequest,
    SandboxError,
    SandboxPolicy,
    SandboxStateError,
    ShutdownSignals,
    ShutdownSignalsConfiguration,
    TerminationPolicy,
    TerminationReport,
    TerminationVerificationError,
    default_shutdown_signals,
    shutdown_on_signals,
)
from isolattice.backend import Boundary, BoundaryCreationRequest, BoundaryTerminationRequest
from tests.unit.test_async_runtime import FakeBackend, FakeSession, exceptions, request

SLEEP = "import time; time.sleep(60)"
INTERRUPT = signal.SIGINT


def test_default_signals_match_the_platform() -> None:
    signals = default_shutdown_signals()
    assert signal.SIGINT in signals
    if sys.platform == "win32":
        assert signal.SIGBREAK in signals
    else:
        assert {signal.SIGTERM, signal.SIGHUP} <= set(signals)


def test_invalid_signal_sets_are_rejected() -> None:
    with pytest.raises(ValueError, match="at least one"):
        ShutdownSignals(ShutdownSignalsConfiguration(()))
    with pytest.raises(ValueError, match="unique"):
        ShutdownSignals(ShutdownSignalsConfiguration((signal.SIGINT, signal.SIGINT)))
    with pytest.raises(TypeError, match="Signals"):
        ShutdownSignals((2,))  # pyrefly: ignore[bad-argument-type]
    if sys.platform != "win32":
        with pytest.raises(ValueError, match="cannot be caught"):
            ShutdownSignals(ShutdownSignalsConfiguration((signal.SIGKILL,)))


def test_signal_cancels_the_block_and_owned_sandboxes_clean_up() -> None:
    previous = signal.getsignal(INTERRUPT)

    async def check() -> None:
        session = FakeSession()
        async with shutdown_on_signals(ShutdownSignalsConfiguration((INTERRUPT,))) as shutdown:
            assert signal.getsignal(INTERRUPT) != previous
            async with (
                Sandbox(SandboxConfiguration(backend=FakeBackend(session))) as sandbox,
                await sandbox.create(SandboxCreateRequest()) as instance,
            ):
                handle = await instance.start(request(SLEEP))
                await session.started.wait()
                signal.raise_signal(INTERRUPT)
                await handle.wait()
            pytest.fail("the block must be cancelled")
        assert shutdown.received is INTERRUPT
        assert session.terminations == 1
        assert all(process.returncode is not None for process in session.processes.values())
        assert asyncio.current_task().cancelling() == 0  # pyrefly: ignore[missing-attribute]

    asyncio.run(check())
    assert signal.getsignal(INTERRUPT) == previous


def test_repeated_signals_do_not_interrupt_cleanup() -> None:
    async def check() -> None:
        session = FakeSession()
        session.terminate_gate = asyncio.Event()

        async def release_after_second_signal() -> None:
            await session.terminating.wait()
            signal.raise_signal(INTERRUPT)
            await asyncio.sleep(0.1)
            assert session.terminate_gate is not None
            session.terminate_gate.set()

        helper = asyncio.create_task(release_after_second_signal())
        async with (
            shutdown_on_signals(ShutdownSignalsConfiguration((INTERRUPT,))) as shutdown,
            Sandbox(SandboxConfiguration(backend=FakeBackend(session))) as sandbox,
            await sandbox.create(SandboxCreateRequest()) as instance,
        ):
            handle = await instance.start(request(SLEEP))
            await session.started.wait()
            signal.raise_signal(INTERRUPT)
            await handle.wait()
        await helper
        assert shutdown.all_received == (INTERRUPT, INTERRUPT)
        assert session.terminations == 1
        assert all(process.returncode is not None for process in session.processes.values())

    asyncio.run(check())


def test_cleanup_failure_is_not_hidden_by_shutdown() -> None:
    async def check() -> None:
        session = FakeSession()
        session.fail_termination = True
        shutdown = shutdown_on_signals(ShutdownSignalsConfiguration((INTERRUPT,)))

        async def run() -> None:
            async with (
                shutdown,
                Sandbox(SandboxConfiguration(backend=FakeBackend(session))) as sandbox,
            ):
                instance = await sandbox.create(SandboxCreateRequest())
                await instance.start(request(SLEEP))
                await session.started.wait()
                signal.raise_signal(INTERRUPT)
                await asyncio.sleep(30)

        with pytest.raises(BaseException) as raised:  # noqa: PT011 - inspected below
            await run()
        assert shutdown.received is INTERRUPT
        assert any(
            isinstance(error, TerminationVerificationError) for error in exceptions(raised.value)
        )

    asyncio.run(check())


def test_unrelated_cancellation_and_errors_propagate() -> None:
    async def body() -> None:
        async with shutdown_on_signals(ShutdownSignalsConfiguration((INTERRUPT,))):
            await asyncio.sleep(30)

    async def check() -> None:
        task = asyncio.create_task(body())
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        with pytest.raises(KeyError):
            async with shutdown_on_signals(ShutdownSignalsConfiguration((INTERRUPT,))) as shutdown:
                raise KeyError("body")
        assert shutdown.received is None

    asyncio.run(check())


def test_signal_after_exit_is_ignored_and_reentry_is_refused() -> None:
    async def check() -> None:
        guard = shutdown_on_signals(ShutdownSignalsConfiguration((INTERRUPT,)))
        async with guard:
            pass
        guard._deliver(INTERRUPT)
        assert asyncio.current_task().cancelling() == 0  # pyrefly: ignore[missing-attribute]
        with pytest.raises(RuntimeError, match="twice"):
            async with guard:
                pass

    asyncio.run(check())


def test_handlers_require_the_main_thread() -> None:
    failures: list[BaseException] = []

    def worker() -> None:
        async def enter() -> None:
            async with shutdown_on_signals(ShutdownSignalsConfiguration((INTERRUPT,))):
                pass

        try:
            asyncio.run(enter())
        except RuntimeError as error:
            failures.append(error)

    thread = threading.Thread(target=worker)
    thread.start()
    thread.join()
    assert len(failures) == 1
    assert "main thread" in str(failures[0])


class CountingSession(FakeSession):
    def __init__(self) -> None:
        super().__init__()
        self.boundaries: list[Boundary] = []
        self.terminated: list[str] = []

    async def create_boundary(self, creation: BoundaryCreationRequest, /) -> Boundary:
        request = creation.execution
        sandbox_id = creation.sandbox_id
        execution_id = creation.execution_id
        register = creation.register

        def track(boundary: Boundary) -> None:
            self.boundaries.append(boundary)
            register(boundary)

        return await super().create_boundary(
            BoundaryCreationRequest(request, sandbox_id, execution_id, track)
        )

    async def terminate(self, termination: BoundaryTerminationRequest, /) -> TerminationReport:
        boundary = termination.boundary
        policy = termination.policy
        force_requested = termination.force_requested
        self.terminated.append(boundary.boundary_id)
        return await super().terminate(
            BoundaryTerminationRequest(boundary, policy, force_requested)
        )


OPERATIONS = st.sampled_from(["cancel", "kill", "wait", "close", "stop", "start"])


@settings(
    max_examples=30,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
)
@given(
    starts=st.integers(min_value=1, max_value=3),
    settle=st.sampled_from([0.0, 0.005, 0.05, 0.3]),
    schedule=st.lists(
        st.tuples(OPERATIONS, st.integers(min_value=0, max_value=2), st.integers(0, 6)),
        min_size=1,
        max_size=6,
    ),
)
def test_concurrent_lifecycle_interleavings_never_leak(
    starts: int, settle: float, schedule: list[tuple[str, int, int]]
) -> None:
    async def check() -> None:
        session = CountingSession()
        termination = TerminationPolicy(graceful_timeout=0.1, cleanup_deadline=30)
        sandbox = Sandbox(SandboxConfiguration(backend=FakeBackend(session)))
        instance = await sandbox.create(
            SandboxCreateRequest(policy=SandboxPolicy(termination=termination))
        )
        handles = [await instance.start(request(SLEEP)) for _ in range(starts)]
        # Race the operations against launches at different points of startup.
        await asyncio.sleep(settle)

        async def operate(operation: str, target: int, yields: int) -> None:
            for _ in range(yields):
                await asyncio.sleep(0)
            handle = handles[target % len(handles)]
            if operation == "start":
                handles.append(await instance.start(request(SLEEP)))
            elif operation == "cancel":
                await handle.cancel(CancellationRequest())
            elif operation == "kill":
                await handle.cancel(CancellationRequest(force=True))
            elif operation == "wait":
                with contextlib.suppress(SandboxError, asyncio.CancelledError, TimeoutError):
                    await asyncio.wait_for(handle.wait(), 0.05)
            elif operation == "close":
                await instance.close()
            else:
                await sandbox.close()

        results = await asyncio.gather(
            *(operate(*step) for step in schedule), return_exceptions=True
        )
        await sandbox.close()
        for result in results:
            if isinstance(result, BaseException):
                # Starting after close is refused explicitly; nothing else may fail.
                assert all(isinstance(error, SandboxStateError) for error in exceptions(result)), (
                    result
                )
        # Every boundary that was ever registered was terminated exactly once.
        assert sorted(session.terminated) == sorted(b.boundary_id for b in session.boundaries)
        assert len(set(session.terminated)) == len(session.terminated)
        assert all(process.returncode is not None for process in session.processes.values())
        assert instance.pending_late_cleanups == 0
        event(f"boundaries={min(len(session.boundaries), 3)}")
        event(f"launched={min(len(session.processes), 3)}")

    asyncio.run(check())
