"""Fault injection for runtime ownership, cleanup and backend-contract violations.

The fakes prove lifecycle bookkeeping only; they provide no isolation.
"""

from __future__ import annotations

import asyncio
import logging
import threading
from typing import TYPE_CHECKING, cast, override

import pytest

from isolattice import (
    ArtifactFetch,
    ArtifactManifest,
    CancellationRequest,
    CheckpointRequest,
    CheckpointRestoreRequest,
    EventKind,
    EventSink,
    ExecutionHandle,
    ExecutionRequest,
    LinuxNamespaceBackendConfiguration,
    LocalArtifactStore,
    LocalArtifactStoreConfiguration,
    MacOSSeatbeltBackendConfiguration,
    Sandbox,
    SandboxArtifactError,
    SandboxBackendError,
    SandboxConfiguration,
    SandboxCreateRequest,
    SandboxEvent,
    SandboxExecutionError,
    SandboxPolicy,
    SandboxStateError,
    SnapshotRequest,
    TerminationPolicy,
    TerminationReport,
    TerminationVerificationError,
    WindowsAppContainerBackendConfiguration,
)
from isolattice import _artifacts as artifact_module
from isolattice import _async as async_module
from isolattice import runtime as runtime_module
from isolattice.backend import (
    Boundary,
    BoundaryCreationRequest,
    BoundaryStartRequest,
    BoundaryTerminationRequest,
    PreparationRequest,
)
from isolattice.backends import linux, macos, windows_appcontainer
from isolattice.backends.windows import _JobHandle, _JobLimits
from tests.unit.test_async_runtime import (
    FakeBackend,
    FakeSession,
    StallingSession,
    _finish_late_cleanups,
    exceptions,
    request,
)

if TYPE_CHECKING:
    from pathlib import Path

_SLEEP = "import time; time.sleep(30)"


class RecordingSink(EventSink):
    def __init__(self) -> None:
        self.events: list[SandboxEvent] = []

    @override
    def emit(self, event: SandboxEvent) -> None:
        self.events.append(event)

    def kinds(self) -> list[EventKind]:
        return [event.kind for event in self.events]


class FailingSink(EventSink):
    @override
    def emit(self, event: SandboxEvent) -> None:
        raise RuntimeError("telemetry is down")


class HeldProcess:
    """An attach client whose ``wait`` stays pending, as when descendants hold pipes."""

    def __init__(self, *, killable: bool = True, lookup_error: bool = False) -> None:
        self.returncode: int | None = None
        self.killable = killable
        self.lookup_error = lookup_error
        self.killed = asyncio.Event()

    async def wait(self) -> int:
        if self.killable:
            await self.killed.wait()
            self.returncode = -9
            return -9
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    def kill(self) -> None:
        if self.lookup_error:
            raise ProcessLookupError
        self.killed.set()


def _process(held: HeldProcess) -> asyncio.subprocess.Process:
    # The runtime touches only ``returncode``, ``wait`` and ``kill`` on attach clients.
    return cast("asyncio.subprocess.Process", held)


def test_root_exit_observes_returncode_while_wait_is_held_open() -> None:
    async def check() -> None:
        process = HeldProcess(killable=False)
        asyncio.get_running_loop().call_later(0.05, setattr, process, "returncode", 7)
        assert await async_module.root_exit(_process(process)) == 7

    asyncio.run(check())


@pytest.mark.parametrize("platform", ["linux", "macos", "appcontainer"])
def test_cancelled_native_preparation_waits_for_allocation_before_cleanup(
    platform: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    async def check() -> None:
        started = asyncio.Event()
        release = threading.Event()
        allocated = threading.Event()
        closes: list[bool] = []
        loop = asyncio.get_running_loop()

        def allocate(*args: object, **kwargs: object) -> None:
            loop.call_soon_threadsafe(started.set)
            if not release.wait(5):
                raise TimeoutError("test allocator was not released")
            allocated.set()

        async def close(*args: object) -> None:
            closes.append(allocated.is_set())

        async def probe(*args: object) -> None:
            return

        if platform == "linux":
            monkeypatch.setattr(linux, "_inspect_host", lambda _: linux._Host(None, 6, frozenset()))
            monkeypatch.setattr(linux.LinuxNamespaceBackend, "_probe", probe)
            target = linux._LinuxSession
            backend = linux.LinuxNamespaceBackend(
                LinuxNamespaceBackendConfiguration(
                    cgroup_root="/sys/fs/cgroup/user.slice/delegated"
                )
            )
        elif platform == "macos":
            monkeypatch.setattr(macos, "_inspect_host", lambda: macos._Host(None, "15.0"))
            monkeypatch.setattr(macos.MacOSSeatbeltBackend, "_probe", probe)
            monkeypatch.setattr(macos.MacOSSeatbeltBackend, "_new_state", lambda *_: tmp_path)
            target = macos._SeatbeltSession
            backend = macos.MacOSSeatbeltBackend(
                MacOSSeatbeltBackendConfiguration(read_only_paths=())
            )
        else:
            monkeypatch.setattr(windows_appcontainer, "_supported_host", lambda: None)
            monkeypatch.setattr(windows_appcontainer.WindowsAppContainerBackend, "_probe", probe)
            target = windows_appcontainer._AppContainerSession
            backend = windows_appcontainer.WindowsAppContainerBackend(
                WindowsAppContainerBackendConfiguration(read_only_paths=())
            )
        monkeypatch.setattr(target, "allocate", allocate)
        monkeypatch.setattr(target, "close", close)
        task = asyncio.create_task(backend.prepare(PreparationRequest(SandboxPolicy(), "a" * 32)))
        try:
            await asyncio.wait_for(started.wait(), 2)
            task.cancel()
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(asyncio.shield(task), 0.1)
            assert closes == []
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert closes == [True]

    asyncio.run(check())


@pytest.mark.parametrize("platform", ["linux", "macos", "appcontainer"])
def test_cancelled_native_boundary_allocation_hands_off_its_resource(
    platform: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    class Job(_JobHandle):
        def __init__(self) -> None:
            self.released = False

        @property
        def closed(self) -> bool:
            return self.released

        def active_processes(self) -> int:
            return 0

        def peak_memory(self) -> int:
            return 0

        def cpu_seconds(self) -> float:
            return 0.0

        def terminate(self) -> None:
            raise AssertionError("an unstarted job must not be terminated")

        def assign(self, process_handle: int) -> None:
            raise AssertionError("an unstarted job must not receive a process")

        def inheritable_assign_handle(self) -> int:
            raise AssertionError("an unstarted job must not be inherited")

        def close(self) -> None:
            self.released = True

    async def check() -> None:
        started = asyncio.Event()
        release = threading.Event()
        loop = asyncio.get_running_loop()
        registered: list[Boundary] = []
        job = Job()

        def wait_for_allocation() -> None:
            loop.call_soon_threadsafe(started.set)
            if not release.wait(5):
                raise TimeoutError("test allocator was not released")

        if platform == "linux":
            current = linux._LinuxSession(
                cgroup_root=tmp_path,
                read_only_paths=(),
                state_directory=None,
                limits=linux._Limits(),
                scratch_bytes=None,
                landlock_abi=1,
                startup_timeout=1,
                helper_interpreter="python",
            )
            current._instance = tmp_path
            monkeypatch.setattr(linux._Limits, "apply", lambda *_: wait_for_allocation())
            monkeypatch.setattr(linux._Limits, "verify", lambda *_: None)
            monkeypatch.setattr(linux, "_populated", lambda _: False)
        elif platform == "macos":
            current = macos._SeatbeltSession(
                read_only_paths=(), startup_timeout=1, helper_interpreter="python"
            )
            current._state = tmp_path
            monkeypatch.setattr(
                current, "_working_directory", lambda *args: (wait_for_allocation(), tmp_path)[1]
            )
            monkeypatch.setattr(current, "_executable", lambda *_: "python")
        else:
            current = windows_appcontainer._AppContainerSession(
                limits=_JobLimits(),
                read_only_paths=(),
                state_directory=None,
                less_privileged=True,
                startup_timeout=1,
                helper_interpreter=tmp_path / "python.exe",
            )
            current._sid = "fake"
            current._root = tmp_path
            current._instance_job = Job()
            monkeypatch.setattr(
                windows_appcontainer, "_new_instance_job", lambda _: (wait_for_allocation(), job)[1]
            )
        task = asyncio.create_task(
            current.create_boundary(
                BoundaryCreationRequest(
                    ExecutionRequest(argv=(r"C:\safe.exe",)),
                    "sandbox",
                    "execution",
                    registered.append,
                )
            )
        )
        try:
            await asyncio.wait_for(started.wait(), 2)
            task.cancel()
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(asyncio.shield(task), 0.1)
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert len(registered) == 1
        report = await current.terminate(
            BoundaryTerminationRequest(
                registered[0],
                TerminationPolicy(
                    graceful_timeout=0,
                    force_timeout=0.1,
                    verification_interval=0.01,
                    total_timeout=1,
                ),
                asyncio.Event(),
            )
        )
        assert report.state == "terminated"
        assert report.resources_released
        if platform == "appcontainer":
            assert job.closed

    asyncio.run(check())


def test_cancelled_staging_allocation_removes_the_created_directory(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    async def check() -> None:
        started = asyncio.Event()
        release = threading.Event()
        loop = asyncio.get_running_loop()
        directory = tmp_path / "owned-staging"

        def make_directory(*, prefix: str, dir: Path | None) -> str:
            directory.mkdir()
            loop.call_soon_threadsafe(started.set)
            if not release.wait(5):
                raise TimeoutError("test staging allocation was not released")
            return str(directory)

        monkeypatch.setattr(artifact_module.tempfile, "mkdtemp", make_directory)
        task = asyncio.create_task(artifact_module.stage(tmp_path))
        try:
            await asyncio.wait_for(started.wait(), 2)
            task.cancel()
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(asyncio.shield(task), 0.1)
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not directory.exists()

    asyncio.run(check())


def test_cancelled_staging_allocation_retains_failed_cleanup(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    async def check() -> None:
        started = asyncio.Event()
        release = threading.Event()
        loop = asyncio.get_running_loop()
        directory = tmp_path / "owned-staging"
        owned: set[Path] = set()
        original_unstage = artifact_module.unstage

        def make_directory(*, prefix: str, dir: Path | None) -> str:
            directory.mkdir()
            loop.call_soon_threadsafe(started.set)
            if not release.wait(5):
                raise TimeoutError("test staging allocation was not released")
            return str(directory)

        async def unstage(_: Path) -> None:
            raise OSError("injected staging cleanup failure")

        monkeypatch.setattr(artifact_module.tempfile, "mkdtemp", make_directory)
        monkeypatch.setattr(artifact_module, "unstage", unstage)
        task = asyncio.create_task(artifact_module.stage(tmp_path, owned_staging=owned))
        try:
            await asyncio.wait_for(started.wait(), 2)
            task.cancel()
        finally:
            release.set()
        with pytest.raises(BaseExceptionGroup, match="staging allocation was cancelled"):
            await task
        assert owned == {directory}
        assert directory.exists()
        await original_unstage(directory)

    asyncio.run(check())


def test_attach_reaping_kills_and_bounds_stuck_clients(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(async_module, "_ATTACH_EXIT_GRACE", 0.01)
    monkeypatch.setattr(async_module, "_ATTACH_REAP_TIMEOUT", 0.05)

    async def check() -> None:
        killable = HeldProcess()
        await async_module.reap_attach(_process(killable))
        assert killable.killed.is_set()
        with pytest.raises(SandboxBackendError, match="could not be reaped"):
            await async_module.reap_attach(_process(HeldProcess(killable=False, lookup_error=True)))

    asyncio.run(check())


class _NoManifestStore(LocalArtifactStore):
    @override
    async def fetch(self, retrieval: ArtifactFetch, /) -> ArtifactManifest:
        destination = retrieval.destination
        await asyncio.to_thread(destination.write_bytes, b"")
        return None  # pyrefly: ignore[bad-return]


def test_store_returning_no_manifest_is_rejected(tmp_path: Path) -> None:
    staging = tmp_path / "staging"
    staging.mkdir()

    async def check() -> None:
        store = _NoManifestStore(LocalArtifactStoreConfiguration(tmp_path))
        async with (
            Sandbox(
                SandboxConfiguration(
                    backend=FakeBackend(FakeSession()),
                    artifact_store=store,
                    staging_directory=staging,
                )
            ) as sandbox,
            await sandbox.create(SandboxCreateRequest()) as instance,
        ):
            with pytest.raises(SandboxArtifactError, match="no ArtifactManifest"):
                await instance.restore(CheckpointRestoreRequest("k"))

    asyncio.run(check())
    assert list(staging.iterdir()) == []


class _ReplacingSession(FakeSession):
    @override
    async def create_boundary(self, creation: BoundaryCreationRequest, /) -> Boundary:
        request = creation.execution
        sandbox_id = creation.sandbox_id
        execution_id = creation.execution_id
        register = creation.register
        boundary = await super().create_boundary(
            BoundaryCreationRequest(request, sandbox_id, execution_id, register)
        )
        register(boundary)
        register(Boundary("other", "fake", sandbox_id, execution_id))
        return boundary


def test_backend_cannot_replace_an_owned_boundary() -> None:
    async def check() -> None:
        session = _ReplacingSession()
        async with (
            Sandbox(SandboxConfiguration(backend=FakeBackend(session))) as sandbox,
            await sandbox.create(SandboxCreateRequest()) as instance,
        ):
            with pytest.raises(SandboxBackendError, match="replace an owned"):
                await instance.run(request("pass"))
        assert session.terminations == 1

    asyncio.run(check())


class _UnregisteredStall(FakeSession):
    """Stalls before registering a boundary and ignores cancellation until released."""

    def __init__(self) -> None:
        super().__init__()
        self.release = asyncio.Event()

    @override
    async def create_boundary(self, creation: BoundaryCreationRequest, /) -> Boundary:
        self.registered.set()
        while not self.release.is_set():
            try:
                await self.release.wait()
            except asyncio.CancelledError:
                continue
        raise RuntimeError("released without a boundary")


def test_late_cleanup_without_a_boundary_reports_the_execution() -> None:
    async def check() -> None:
        sink = RecordingSink()
        session = _UnregisteredStall()
        policy = SandboxPolicy(termination=TerminationPolicy(cleanup_deadline=0.2))
        sandbox = Sandbox(SandboxConfiguration(backend=FakeBackend(session), event_sink=sink))
        instance = await sandbox.create(SandboxCreateRequest(policy=policy))
        handle = await instance.start(request(_SLEEP))
        await session.registered.wait()
        with pytest.raises(TerminationVerificationError) as raised:
            await handle.cancel(CancellationRequest())
        report = raised.value.report
        assert report is not None
        assert report.boundary_id == handle.execution_id
        assert not any("reconcile" in note for note in report.notes)
        session.release.set()
        await _finish_late_cleanups(instance)
        finished = [e for e in sink.events if e.kind is EventKind.LATE_CLEANUP_FINISHED]
        assert finished
        assert finished[0].detail["released"] is False
        with pytest.raises(BaseExceptionGroup):
            await sandbox.close()

    asyncio.run(check())


class _FailingLateTermination(StallingSession):
    @override
    async def terminate(self, termination: BoundaryTerminationRequest, /) -> TerminationReport:
        boundary = termination.boundary
        policy = termination.policy
        force_requested = termination.force_requested
        await super().terminate(BoundaryTerminationRequest(boundary, policy, force_requested))
        task = asyncio.current_task()
        if task is not None and task.cancelling():
            # Honour the cancellation that arrived while the stall ignored it.
            raise asyncio.CancelledError
        raise TerminationVerificationError("late termination could not be verified")


@pytest.mark.parametrize("outcome", ["error", "cancelled"])
def test_failed_or_cancelled_late_cleanup_is_reported(outcome: str) -> None:
    async def check() -> None:
        sink = RecordingSink()
        session = _FailingLateTermination("terminate")
        policy = SandboxPolicy(termination=TerminationPolicy(cleanup_deadline=0.2))
        sandbox = Sandbox(SandboxConfiguration(backend=FakeBackend(session), event_sink=sink))
        instance = await sandbox.create(SandboxCreateRequest(policy=policy))
        handle = await instance.start(request(_SLEEP))
        await session.started.wait()
        with pytest.raises((TerminationVerificationError, BaseExceptionGroup)):
            await handle.cancel(CancellationRequest(force=True))
        (late,) = tuple(instance._late_cleanups)
        if outcome == "cancelled":
            late.cancel()
        session.release.set()
        await _finish_late_cleanups(instance)
        failed = [e for e in sink.events if e.kind is EventKind.LATE_CLEANUP_FAILED]
        expected = "CancelledError" if outcome == "cancelled" else "TerminationVerificationError"
        assert [event.detail["error"] for event in failed] == [expected]
        session.release.set()
        for process in session.processes.values():
            if process.returncode is None:
                process.kill()
                await process.wait()
        with pytest.raises(BaseExceptionGroup):
            await sandbox.close()

    asyncio.run(check())


def test_stdin_rejected_by_the_workload_is_reported() -> None:
    async def check() -> None:
        async with (
            Sandbox(SandboxConfiguration(backend=FakeBackend(FakeSession()))) as sandbox,
            await sandbox.create(SandboxCreateRequest()) as instance,
        ):
            with pytest.raises(SandboxExecutionError, match="closed stdin"):
                await instance.run(
                    request("import os; os.close(0)", stdin=b"x" * (16 * 1024 * 1024))
                )

    asyncio.run(check())


class _PipelessSession(FakeSession):
    def __init__(self, missing: str) -> None:
        super().__init__()
        self.missing = missing

    @override
    async def start_boundary(self, start: BoundaryStartRequest, /) -> asyncio.subprocess.Process:
        boundary = start.boundary
        request = start.execution
        process = await super().start_boundary(BoundaryStartRequest(boundary, request))
        if self.missing == "stdout":
            process.stdout = None
        else:
            stdin = process.stdin
            assert stdin is not None
            stdin.close()
            process.stdin = None
        return process


@pytest.mark.parametrize(
    ("missing", "message"), [("stdout", "output pipes"), ("stdin", "provide stdin")]
)
def test_attach_processes_must_provide_their_pipes(missing: str, message: str) -> None:
    async def check() -> None:
        session = _PipelessSession(missing)
        async with (
            Sandbox(SandboxConfiguration(backend=FakeBackend(session))) as sandbox,
            await sandbox.create(SandboxCreateRequest()) as instance,
        ):
            with pytest.raises(SandboxBackendError, match=message):
                await instance.run(request("import sys; sys.stdin.read()", stdin=b"in"))
        assert session.terminations == 1

    asyncio.run(check())


class _StdinCloseFails(FakeSession):
    @override
    async def start_boundary(self, start: BoundaryStartRequest, /) -> asyncio.subprocess.Process:
        boundary = start.boundary
        request = start.execution
        process = await super().start_boundary(BoundaryStartRequest(boundary, request))
        stdin = process.stdin
        assert stdin is not None
        real_close = stdin.close

        def close() -> None:
            real_close()
            raise OSError("injected stdin close failure")

        stdin.close = close
        return process


def test_cleanup_failures_are_all_retained(monkeypatch: pytest.MonkeyPatch) -> None:
    async def failing_reap(process: asyncio.subprocess.Process) -> None:
        if process.returncode is None:
            process.kill()
            await process.wait()
        raise SandboxBackendError("injected reap failure")

    async def failing_release(self: runtime_module.ExecutionHandle) -> None:
        raise OSError("injected staging failure")

    monkeypatch.setattr(runtime_module, "reap_attach", failing_reap)
    monkeypatch.setattr(runtime_module.ExecutionHandle, "_release_staging", failing_release)

    async def check() -> None:
        session = _StdinCloseFails()
        sandbox = Sandbox(SandboxConfiguration(backend=FakeBackend(session)))
        instance = await sandbox.create(SandboxCreateRequest())
        handle = await instance.start(request(_SLEEP, stdin=b""))
        await session.started.wait()
        with pytest.raises(BaseExceptionGroup) as raised:
            await handle.cancel(CancellationRequest())
        messages = {str(error) for error in exceptions(raised.value)}
        assert {
            "injected stdin close failure",
            "injected reap failure",
            "injected staging failure",
        } <= messages
        with pytest.raises(BaseExceptionGroup):
            await sandbox.close()

    asyncio.run(check())


class _OpenPipeSession(FakeSession):
    """Returns an attach client whose output pipe never reaches end of file."""

    @override
    async def start_boundary(self, start: BoundaryStartRequest, /) -> asyncio.subprocess.Process:
        boundary = start.boundary
        request = start.execution
        process = await super().start_boundary(BoundaryStartRequest(boundary, request))
        process.stdout = asyncio.StreamReader()
        return process


def test_output_pipes_that_never_close_are_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(runtime_module, "_DRAIN_TIMEOUT", 0.05)

    async def check() -> None:
        session = _OpenPipeSession()
        async with Sandbox(SandboxConfiguration(backend=FakeBackend(session))) as sandbox:
            instance = await sandbox.create(SandboxCreateRequest())
            handle = await instance.start(request(_SLEEP))
            await session.started.wait()
            with pytest.raises(SandboxBackendError, match="did not close"):
                await handle.cancel(CancellationRequest())
            with pytest.raises(BaseExceptionGroup):
                await instance.close()
            sandbox._instances.clear()

    asyncio.run(check())


def test_owner_task_cancellation_stops_and_cleans_up() -> None:
    async def check() -> None:
        session = FakeSession()
        async with (
            Sandbox(SandboxConfiguration(backend=FakeBackend(session))) as sandbox,
            await sandbox.create(SandboxCreateRequest()) as instance,
        ):
            handle = await instance.start(request(_SLEEP))
            await session.started.wait()
            handle._task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await handle.wait()
            assert handle._task.cancelled() or handle._task.exception() is not None
        assert session.terminations == 1

    asyncio.run(check())


def test_cancellation_during_cleanup_of_a_finished_workload_is_reported() -> None:
    async def check() -> None:
        session = FakeSession()
        session.terminate_gate = asyncio.Event()
        async with (
            Sandbox(SandboxConfiguration(backend=FakeBackend(session))) as sandbox,
            await sandbox.create(SandboxCreateRequest()) as instance,
        ):
            handle = await instance.start(request("pass"))
            async for _ in handle.output():
                pass
            await session.terminating.wait()
            handle._task.cancel()
            await asyncio.sleep(0.01)
            session.terminate_gate.set()
            with pytest.raises(asyncio.CancelledError):
                await handle.wait()

    asyncio.run(check())


class _ReportlessSession(FakeSession):
    return_report = False

    @override
    async def terminate(self, termination: BoundaryTerminationRequest, /) -> TerminationReport:
        boundary = termination.boundary
        policy = termination.policy
        force_requested = termination.force_requested
        report = await super().terminate(
            BoundaryTerminationRequest(boundary, policy, force_requested)
        )
        if self.return_report:
            return report
        return None  # pyrefly: ignore[bad-return]


def test_completion_without_a_termination_report_is_a_backend_error() -> None:
    async def check() -> None:
        session = _ReportlessSession()
        sandbox = Sandbox(SandboxConfiguration(backend=FakeBackend(session)))
        instance = await sandbox.create(SandboxCreateRequest())
        with pytest.raises(SandboxBackendError, match="verified termination report"):
            await instance.run(request("pass"))
        with pytest.raises(BaseExceptionGroup):
            await instance.close()
        session.return_report = True
        await instance.close()
        await sandbox.close()

    asyncio.run(check())


def test_cancelled_wait_stops_the_execution_and_keeps_cleanup_errors() -> None:
    async def check() -> None:
        session = FakeSession()
        session.fail_termination = True
        sandbox = Sandbox(SandboxConfiguration(backend=FakeBackend(session)))
        instance = await sandbox.create(SandboxCreateRequest())
        handle = await instance.start(request(_SLEEP))
        await session.started.wait()
        waiter = asyncio.create_task(handle.wait())
        await asyncio.sleep(0.01)
        waiter.cancel()
        with pytest.raises(BaseExceptionGroup) as raised:
            await waiter
        kinds = {type(error) for error in exceptions(raised.value)}
        assert {asyncio.CancelledError, TerminationVerificationError} <= kinds
        with pytest.raises(BaseExceptionGroup):
            await sandbox.close()

    asyncio.run(check())


def test_cancelled_run_keeps_cleanup_errors() -> None:
    async def check() -> None:
        session = FakeSession()
        session.fail_termination = True
        sandbox = Sandbox(SandboxConfiguration(backend=FakeBackend(session)))
        instance = await sandbox.create(SandboxCreateRequest())
        runner = asyncio.create_task(instance.run(request(_SLEEP)))
        await session.started.wait()
        runner.cancel()
        with pytest.raises(BaseExceptionGroup) as raised:
            await runner
        kinds = {type(error) for error in exceptions(raised.value)}
        assert {asyncio.CancelledError, TerminationVerificationError} <= kinds
        with pytest.raises(BaseExceptionGroup):
            await sandbox.close()

    asyncio.run(check())


def test_instance_and_owner_state_guards() -> None:
    async def check() -> None:
        session = FakeSession()
        sandbox = Sandbox(SandboxConfiguration(backend=FakeBackend(session)))
        with pytest.raises(TypeError, match="SandboxPolicy"):
            await sandbox.create(SandboxCreateRequest(policy={}))  # pyrefly: ignore[bad-argument-type]
        instance = await sandbox.create(
            SandboxCreateRequest(policy=SandboxPolicy(workspace=False, max_concurrent_executions=1))
        )
        with pytest.raises(TypeError, match="ExecutionRequest"):
            await instance.start(("python",))  # pyrefly: ignore[bad-argument-type]
        await instance.close()
        with pytest.raises(SandboxStateError, match="not ready"):
            async with instance:
                pass
        with pytest.raises(SandboxStateError, match="not accepting"):
            await instance.start(request("pass"))
        await sandbox.close()
        await sandbox.close()
        with pytest.raises(SandboxStateError, match="closed"):
            async with sandbox:
                pass
        with pytest.raises(SandboxStateError, match="closed"):
            await sandbox.discover()
        with pytest.raises(SandboxStateError, match="closed"):
            await sandbox.create(SandboxCreateRequest())

    asyncio.run(check())


def test_restore_respects_instance_state_and_concurrency(tmp_path: Path) -> None:
    store_root = tmp_path / "store"
    store_root.mkdir()
    staging = tmp_path / "staging"
    staging.mkdir()
    from tests.unit.test_runtime_artifacts import WorkspaceSession

    async def check() -> None:
        session = WorkspaceSession(tmp_path)
        store = LocalArtifactStore(LocalArtifactStoreConfiguration(store_root))
        async with Sandbox(
            SandboxConfiguration(
                backend=FakeBackend(session), artifact_store=store, staging_directory=staging
            )
        ) as sandbox:
            instance = await sandbox.create(
                SandboxCreateRequest(policy=SandboxPolicy(max_concurrent_executions=1))
            )
            handle = await instance.start(request(_SLEEP))
            await session.started.wait()
            await handle.checkpoint(CheckpointRequest("run"))
            with pytest.raises(SandboxStateError, match="concurrency"):
                await instance.restore(CheckpointRestoreRequest("run"))
            with pytest.raises(SandboxStateError, match="concurrency"):
                await instance.start(request("pass"))
            await handle.cancel(CancellationRequest(force=True))
            await instance.close()
            with pytest.raises(SandboxStateError, match="not accepting"):
                await instance.restore(CheckpointRestoreRequest("run"))
            instance.policy = SandboxPolicy(workspace=True)
            with pytest.raises(SandboxStateError, match="not ready for a snapshot"):
                await instance.snapshot(SnapshotRequest("late"))

    asyncio.run(check())
    assert list(staging.iterdir()) == []


def test_sandbox_validates_extension_arguments() -> None:
    backend = FakeBackend(FakeSession())
    with pytest.raises(TypeError, match="Backend"):
        Sandbox(SandboxConfiguration(backend=object()))  # pyrefly: ignore[bad-argument-type]
    with pytest.raises(TypeError, match="ArtifactStore"):
        Sandbox(SandboxConfiguration(backend=backend, artifact_store=object()))  # pyrefly: ignore[bad-argument-type]
    with pytest.raises(TypeError, match="EventSink"):
        Sandbox(SandboxConfiguration(backend=backend, event_sink=object()))  # pyrefly: ignore[bad-argument-type]
    with pytest.raises(TypeError, match="path"):
        Sandbox(SandboxConfiguration(backend=backend, staging_directory=1))  # pyrefly: ignore[bad-argument-type]


def test_event_sink_failures_are_logged_not_raised(caplog: pytest.LogCaptureFixture) -> None:
    async def check() -> None:
        async with (
            Sandbox(
                SandboxConfiguration(backend=FakeBackend(FakeSession()), event_sink=FailingSink())
            ) as sandbox,
            await sandbox.create(SandboxCreateRequest()) as instance,
        ):
            result = await instance.run(request("pass"))
            assert result.exit_code == 0

    with caplog.at_level(logging.ERROR, logger="isolattice"):
        asyncio.run(check())
    assert any("event sink failed" in record.getMessage() for record in caplog.records)
    assert "telemetry is down" not in caplog.text


def test_body_and_cleanup_failures_are_combined() -> None:
    async def check() -> None:
        session = FakeSession()
        session.fail_termination = True
        handles: list[ExecutionHandle] = []

        async def failing_body() -> None:
            async with (
                Sandbox(SandboxConfiguration(backend=FakeBackend(session))) as sandbox,
                await sandbox.create(SandboxCreateRequest()) as instance,
            ):
                handles.append(await instance.start(request(_SLEEP)))
                await session.started.wait()
                raise KeyError("body")

        with pytest.raises(BaseExceptionGroup) as raised:
            await failing_body()
        leaves = exceptions(raised.value)
        assert any(isinstance(error, KeyError) for error in leaves)
        assert any(isinstance(error, TerminationVerificationError) for error in leaves)
        assert handles[0]._task.done()

    asyncio.run(check())
