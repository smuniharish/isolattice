"""Contracts for SandboxPool, RestartPolicy and run_supervised with test doubles.

The doubles run real host subprocesses but provide no isolation; these tests prove
pool admission, replacement, ordering and restart decisions, not containment.
"""

from __future__ import annotations

import asyncio
import math
from typing import TYPE_CHECKING

import pytest
from hypothesis import given
from hypothesis import strategies as st

from isolattice import (
    EventKind,
    ExecutionBatchRequest,
    RecordingEventSink,
    RestartPolicy,
    Sandbox,
    SandboxBackendError,
    SandboxConfiguration,
    SandboxCreateRequest,
    SandboxPool,
    SandboxPoolConfiguration,
    SandboxStateError,
    SandboxTimeoutError,
    SupervisedExecutionRequest,
    TerminationVerificationError,
    run_supervised,
)
from tests.unit.test_async_runtime import FakeBackend, FakeSession, exceptions, request

if TYPE_CHECKING:
    from pathlib import Path

    from isolattice.backend import PreparationRequest


class SessionFactory(FakeBackend):
    """Creates a separate test-double session for every prepared instance."""

    def __init__(self, *, fail_at: int | None = None) -> None:
        super().__init__(FakeSession())
        self.sessions: list[FakeSession] = []
        self.fail_at = fail_at

    async def prepare(self, preparation: PreparationRequest, /) -> FakeSession:
        if self.fail_at is not None and len(self.sessions) == self.fail_at:
            self.sessions.append(FakeSession())
            raise SandboxBackendError("injected preparation failure")
        session = FakeSession()
        self.sessions.append(session)
        return session


def _counter(path: Path, failures: int, code: int = 3) -> str:
    return (
        "import pathlib, sys\n"
        f"p = pathlib.Path({str(path)!r})\n"
        "n = int(p.read_text()) if p.exists() else 0\n"
        "p.write_text(str(n + 1))\n"
        f"sys.exit({code} if n < {failures} else 0)\n"
    )


def test_pool_map_keeps_order_and_bounds_instances() -> None:
    async def check() -> None:
        backend = SessionFactory()
        async with (
            Sandbox(SandboxConfiguration(backend=backend)) as sandbox,
            SandboxPool(SandboxPoolConfiguration(sandbox, size=2)) as pool,
        ):
            assert (pool.state, pool.instances) == ("open", 2)
            results = await pool.map(
                ExecutionBatchRequest(request(f"print({index})") for index in range(5))
            )
            assert [result.stdout.strip() for result in results] == [
                str(index).encode() for index in range(5)
            ]
            assert len({result.sandbox_id for result in results}) == 2
            single = await pool.run(request("import sys; sys.exit(4)"))
            assert single.exit_code == 4
        assert pool.state == "closed"
        assert len(backend.sessions) == 2

    asyncio.run(check())


@pytest.mark.parametrize(
    ("kwargs", "error"),
    [
        ({"size": 0}, ValueError),
        ({"size": True}, ValueError),
        ({"size": 1025}, ValueError),
        ({"size": 1, "max_pending": -1}, ValueError),
        ({"size": 1, "policy": object()}, TypeError),
    ],
)
def test_pool_validates_configuration(kwargs: dict[str, object], error: type[Exception]) -> None:
    async def check() -> None:
        async with Sandbox(SandboxConfiguration(backend=SessionFactory())) as sandbox:
            with pytest.raises(error):
                SandboxPoolConfiguration(sandbox, **kwargs)  # type: ignore[arg-type]

    asyncio.run(check())
    with pytest.raises(TypeError, match="Sandbox"):
        SandboxPoolConfiguration(object(), size=1)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="SandboxPoolConfiguration"):
        SandboxPool(object())  # type: ignore[arg-type]


def test_pool_admission_requires_open_and_bounds_waiters() -> None:
    async def check() -> None:
        backend = SessionFactory()
        async with Sandbox(SandboxConfiguration(backend=backend)) as sandbox:
            pool = SandboxPool(SandboxPoolConfiguration(sandbox, size=1, max_pending=0))
            with pytest.raises(SandboxStateError, match="not open"):
                await pool.run(request("pass"))
            await pool.open()
            with pytest.raises(SandboxStateError, match="already opened"):
                await pool.open()
            with pytest.raises(TypeError, match="ExecutionRequest"):
                await pool.run(("python",))  # type: ignore[arg-type]
            backend.sessions[0].start_gate = asyncio.Event()
            busy = asyncio.create_task(pool.run(request("print('busy')")))
            await backend.sessions[0].launching.wait()
            with pytest.raises(SandboxStateError, match="wait queue is full"):
                await pool.run(request("pass"))
            backend.sessions[0].start_gate.set()
            assert (await busy).stdout.strip() == b"busy"
            await pool.close()
            await pool.close()
            with pytest.raises(SandboxStateError, match="not open"):
                await pool.run(request("pass"))

    asyncio.run(check())


def test_closing_the_pool_wakes_waiters_and_stops_running_work() -> None:
    async def check() -> None:
        backend = SessionFactory()
        async with Sandbox(SandboxConfiguration(backend=backend)) as sandbox:
            pool = SandboxPool(SandboxPoolConfiguration(sandbox, size=1))
            await pool.open()
            running = asyncio.create_task(pool.run(request("import time; time.sleep(30)")))
            await backend.sessions[0].started.wait()
            waiting = asyncio.create_task(pool.run(request("pass")))
            await asyncio.sleep(0.05)
            await pool.close()
            with pytest.raises(SandboxStateError, match="closed or has no healthy"):
                await waiting
            with pytest.raises(BaseException):  # noqa: B017, PT011 - stopped by close()
                await running
            assert backend.sessions[0].terminations == 1

    asyncio.run(check())


def test_unhealthy_instances_are_retired_replaced_and_reported() -> None:
    async def check() -> None:
        backend = SessionFactory()
        sandbox = Sandbox(SandboxConfiguration(backend=backend))
        pool = SandboxPool(SandboxPoolConfiguration(sandbox, size=1))
        await pool.open()
        backend.sessions[0].fail_termination = True
        with pytest.raises(TerminationVerificationError):
            await pool.run(request("pass"))
        assert (pool.instances, len(backend.sessions)) == (1, 2)
        replacement = await pool.run(request("print('ok')"))
        assert replacement.stdout.strip() == b"ok"
        with pytest.raises(BaseExceptionGroup) as raised:
            await pool.close()
        assert any(
            isinstance(error, TerminationVerificationError) for error in exceptions(raised.value)
        )
        assert pool.state == "failed"
        with pytest.raises(BaseExceptionGroup):
            await sandbox.close()

    asyncio.run(check())


def test_failed_replacement_fails_the_empty_pool_closed() -> None:
    async def check() -> None:
        backend = SessionFactory(fail_at=1)
        sandbox = Sandbox(SandboxConfiguration(backend=backend))
        pool = SandboxPool(SandboxPoolConfiguration(sandbox, size=1))
        await pool.open()
        backend.sessions[0].fail_termination = True
        with pytest.raises(TerminationVerificationError):
            await pool.run(request("pass"))
        assert (pool.state, pool.instances) == ("failed", 0)
        with pytest.raises(SandboxStateError):
            await pool.run(request("pass"))
        with pytest.raises(BaseExceptionGroup) as raised:
            await pool.close()
        kinds = {type(error) for error in exceptions(raised.value)}
        assert {SandboxBackendError, TerminationVerificationError} <= kinds
        with pytest.raises(BaseExceptionGroup):
            await sandbox.close()

    asyncio.run(check())


def test_open_failure_closes_created_instances() -> None:
    async def check() -> None:
        backend = SessionFactory(fail_at=1)
        async with Sandbox(SandboxConfiguration(backend=backend)) as sandbox:
            pool = SandboxPool(SandboxPoolConfiguration(sandbox, size=3))
            with pytest.raises(SandboxBackendError, match="preparation"):
                await pool.open()
            assert (pool.state, pool.instances) == ("failed", 0)
            assert not sandbox._instances

    asyncio.run(check())


def test_supervisor_restarts_failed_exits_with_backoff_events(tmp_path: Path) -> None:
    async def check() -> None:
        events = RecordingEventSink()
        async with (
            Sandbox(SandboxConfiguration(backend=SessionFactory(), event_sink=events)) as sandbox,
            await sandbox.create(SandboxCreateRequest()) as instance,
        ):
            supervised = await run_supervised(
                SupervisedExecutionRequest(
                    instance,
                    request(_counter(tmp_path / "count", failures=2)),
                    restart=RestartPolicy(initial_delay=0.01, multiplier=3),
                )
            )
        assert supervised.result.exit_code == 0
        assert [(attempt.exit_code, attempt.timed_out) for attempt in supervised.restarts] == [
            (3, False),
            (3, False),
        ]
        assert all(attempt.termination.resources_released for attempt in supervised.restarts)
        restarting = [
            event for event in events.events if event.kind is EventKind.EXECUTION_RESTARTING
        ]
        assert [dict(event.detail) for event in restarting] == [
            {"restart": 1, "exit_code": 3, "timed_out": False, "delay_ms": 10},
            {"restart": 2, "exit_code": 3, "timed_out": False, "delay_ms": 30},
        ]
        assert all(event.execution_id for event in restarting)

    asyncio.run(check())


def test_supervisor_stops_when_restarts_are_exhausted_or_not_requested(tmp_path: Path) -> None:
    async def check() -> None:
        async with (
            Sandbox(SandboxConfiguration(backend=SessionFactory())) as sandbox,
            await sandbox.create(SandboxCreateRequest()) as instance,
        ):
            exhausted = await run_supervised(
                SupervisedExecutionRequest(
                    instance,
                    request(_counter(tmp_path / "a", failures=99, code=5)),
                    restart=RestartPolicy(max_restarts=2, initial_delay=0),
                )
            )
            other = await run_supervised(
                SupervisedExecutionRequest(
                    instance,
                    request(_counter(tmp_path / "b", failures=99, code=5)),
                    restart=RestartPolicy(initial_delay=0, restart_exit_codes=frozenset({7})),
                )
            )
            succeeded = await run_supervised(SupervisedExecutionRequest(instance, request("pass")))
        assert (exhausted.result.exit_code, len(exhausted.restarts)) == (5, 2)
        assert (other.result.exit_code, other.restarts) == (5, ())
        assert (succeeded.result.exit_code, succeeded.restarts) == (0, ())
        assert (tmp_path / "a").read_text() == "3"

    asyncio.run(check())


def test_supervisor_restarts_verified_timeouts_then_raises() -> None:
    async def check() -> None:
        events = RecordingEventSink()
        async with (
            Sandbox(SandboxConfiguration(backend=SessionFactory(), event_sink=events)) as sandbox,
            await sandbox.create(SandboxCreateRequest()) as instance,
        ):
            with pytest.raises(SandboxTimeoutError) as raised:
                await run_supervised(
                    SupervisedExecutionRequest(
                        instance,
                        request("import time; time.sleep(30)", timeout=0.3),
                        restart=RestartPolicy(max_restarts=1, initial_delay=0),
                    )
                )
            assert raised.value.report is not None
            with pytest.raises(SandboxTimeoutError):
                await run_supervised(
                    SupervisedExecutionRequest(
                        instance,
                        request("import time; time.sleep(30)", timeout=0.3),
                        restart=RestartPolicy(initial_delay=0, restart_on_timeout=False),
                    )
                )
        restarting = [
            event for event in events.events if event.kind is EventKind.EXECUTION_RESTARTING
        ]
        assert [dict(event.detail) for event in restarting] == [
            {"restart": 1, "exit_code": None, "timed_out": True, "delay_ms": 0}
        ]
        assert restarting[0].execution_id is None

    asyncio.run(check())


def test_uncertain_termination_is_never_restarted() -> None:
    async def check() -> None:
        events = RecordingEventSink()
        backend = SessionFactory()
        sandbox = Sandbox(SandboxConfiguration(backend=backend, event_sink=events))
        instance = await sandbox.create(SandboxCreateRequest())
        backend.sessions[0].fail_termination = True
        with pytest.raises(TerminationVerificationError):
            await run_supervised(
                SupervisedExecutionRequest(instance, request("import sys; sys.exit(1)"))
            )
        assert backend.sessions[0].terminations == 1
        assert EventKind.EXECUTION_RESTARTING not in {event.kind for event in events.events}
        with pytest.raises(BaseExceptionGroup):
            await sandbox.close()

    asyncio.run(check())


def test_supervisor_over_a_pool_continues_on_a_replacement(tmp_path: Path) -> None:
    async def check() -> None:
        backend = SessionFactory()
        async with (
            Sandbox(SandboxConfiguration(backend=backend)) as sandbox,
            SandboxPool(SandboxPoolConfiguration(sandbox, size=1)) as pool,
        ):
            supervised = await run_supervised(
                SupervisedExecutionRequest(
                    pool,
                    request(_counter(tmp_path / "count", failures=1)),
                    restart=RestartPolicy(initial_delay=0),
                )
            )
        assert (supervised.result.exit_code, len(supervised.restarts)) == (0, 1)

    asyncio.run(check())


def test_supervisor_validates_arguments() -> None:
    async def check() -> None:
        async with (
            Sandbox(SandboxConfiguration(backend=SessionFactory())) as sandbox,
            await sandbox.create(SandboxCreateRequest()) as instance,
        ):
            with pytest.raises(TypeError, match="runner"):
                await run_supervised(SupervisedExecutionRequest(object(), request("pass")))  # type: ignore[arg-type]
            with pytest.raises(TypeError, match="ExecutionRequest"):
                await run_supervised(SupervisedExecutionRequest(instance, ("x",)))  # type: ignore[arg-type]
            with pytest.raises(TypeError, match="RestartPolicy"):
                await run_supervised(
                    SupervisedExecutionRequest(instance, request("pass"), restart=3)  # type: ignore[arg-type]
                )

    asyncio.run(check())


@pytest.mark.parametrize(
    ("kwargs", "error"),
    [
        ({"max_restarts": -1}, ValueError),
        ({"max_restarts": 1001}, ValueError),
        ({"max_restarts": True}, ValueError),
        ({"initial_delay": math.nan}, ValueError),
        ({"initial_delay": "1"}, TypeError),
        ({"max_delay": math.inf}, ValueError),
        ({"multiplier": 0.5}, ValueError),
        ({"initial_delay": 5, "max_delay": 1}, ValueError),
        ({"restart_exit_codes": frozenset()}, TypeError),
        ({"restart_exit_codes": {1}}, TypeError),
        ({"restart_exit_codes": frozenset({0})}, ValueError),
        ({"restart_exit_codes": frozenset({True})}, ValueError),
        ({"restart_on_timeout": 1}, TypeError),
    ],
)
def test_restart_policy_validation(kwargs: dict[str, object], error: type[Exception]) -> None:
    with pytest.raises(error):
        RestartPolicy(**kwargs)  # type: ignore[arg-type]


def test_restart_policy_decisions() -> None:
    policy = RestartPolicy(restart_exit_codes=frozenset({2, -9}))
    assert (policy.restarts_exit_code(2), policy.restarts_exit_code(-9)) == (True, True)
    assert (policy.restarts_exit_code(0), policy.restarts_exit_code(1)) == (False, False)
    assert RestartPolicy().restarts_exit_code(1)
    assert not RestartPolicy().restarts_exit_code(0)
    with pytest.raises(ValueError, match="positive"):
        policy.delay(0)
    assert RestartPolicy(multiplier=1e300, max_delay=7).delay(1000) == 7


@given(
    initial=st.floats(min_value=0, max_value=10),
    extra=st.floats(min_value=0, max_value=100),
    multiplier=st.floats(min_value=1, max_value=1e6),
    restart=st.integers(min_value=1, max_value=999),
)
def test_restart_delays_are_monotonic_and_capped(
    initial: float, extra: float, multiplier: float, restart: int
) -> None:
    policy = RestartPolicy(initial_delay=initial, max_delay=initial + extra, multiplier=multiplier)
    assert policy.delay(1) == initial
    assert policy.delay(restart) <= policy.delay(restart + 1) <= policy.max_delay
