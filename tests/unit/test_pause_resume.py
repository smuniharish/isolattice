"""Pause and resume contracts with test doubles and scripted engines.

These tests prove runtime state handling, engine command ordering, failure retention
and that termination resumes a paused boundary first. They do not prove that any
engine or kernel freezes a workload; the live integration tests do that.
"""

from __future__ import annotations

import asyncio
import json
from typing import TYPE_CHECKING

import pytest

from isolattice import (
    BackendReport,
    CancellationRequest,
    Capability,
    CapabilityState,
    CheckpointRequest,
    ContainerSnapshotRequest,
    EventKind,
    RecordingEventSink,
    Sandbox,
    SandboxBackendError,
    SandboxCapabilityError,
    SandboxConfiguration,
    SandboxCreateRequest,
    SandboxExecutionError,
    SandboxStateError,
    TerminationPolicy,
    TerminationReport,
)
from isolattice.backend import Boundary, BoundaryTerminationRequest
from isolattice.backends import _cli, docker, linux, podman
from tests.unit.test_async_runtime import FakeBackend, FakeSession, request

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from isolattice.termination import (
        DriverTerminationRequest,
        TerminationProgress,
    )

_SANDBOX = "s" * 32
_EXECUTION = "e" * 32
_CONTAINER = "c" * 64
_SLEEP = "import time; time.sleep(30)"


class PausingSession(FakeSession):
    """Records pause requests; it does not freeze anything."""

    def __init__(self) -> None:
        super().__init__()
        self.calls: list[str] = []
        self.fail_resume = False

    async def pause_boundary(self, boundary: Boundary) -> None:
        self.calls.append(f"pause:{boundary.boundary_id}")

    async def resume_boundary(self, boundary: Boundary) -> None:
        self.calls.append(f"resume:{boundary.boundary_id}")
        if self.fail_resume:
            raise SandboxBackendError("injected resume failure")


def test_pause_and_resume_track_state_and_emit_events() -> None:
    async def check() -> None:
        session = PausingSession()
        events = RecordingEventSink()
        async with (
            Sandbox(
                SandboxConfiguration(backend=FakeBackend(session), event_sink=events)
            ) as sandbox,
            await sandbox.create(SandboxCreateRequest()) as instance,
        ):
            handle = await instance.start(request(_SLEEP))
            await session.started.wait()
            await handle.pause()
            assert handle.paused
            with pytest.raises(SandboxStateError, match="already paused"):
                await handle.pause()
            with pytest.raises(SandboxStateError, match="resume the paused execution"):
                await handle.checkpoint(CheckpointRequest("unused"))
            with pytest.raises(SandboxStateError, match="resume the paused execution"):
                await handle.snapshot_container(ContainerSnapshotRequest("unused"))
            await handle.resume()
            assert not handle.paused
            with pytest.raises(SandboxStateError, match="only a paused execution"):
                await handle.resume()
            await handle.cancel(CancellationRequest())
            with pytest.raises(SandboxStateError, match="only a running execution"):
                await handle.pause()
        boundary_id = handle.execution_id
        assert session.calls == [f"pause:{boundary_id}", f"resume:{boundary_id}"]
        kinds = [event.kind for event in events.events]
        paused = kinds.index(EventKind.EXECUTION_PAUSED)
        assert kinds[paused + 1] is EventKind.EXECUTION_RESUMED

    asyncio.run(check())


def test_failed_resume_keeps_the_execution_paused_and_can_be_retried() -> None:
    async def check() -> None:
        session = PausingSession()
        async with (
            Sandbox(SandboxConfiguration(backend=FakeBackend(session))) as sandbox,
            await sandbox.create(SandboxCreateRequest()) as instance,
        ):
            handle = await instance.start(request(_SLEEP))
            await session.started.wait()
            await handle.pause()
            session.fail_resume = True
            with pytest.raises(SandboxBackendError, match="injected"):
                await handle.resume()
            assert handle.paused
            session.fail_resume = False
            await handle.resume()
            assert not handle.paused
            await handle.cancel(CancellationRequest())

    asyncio.run(check())


def test_unsupported_pause_fails_closed_without_changing_state() -> None:
    async def check() -> None:
        session = FakeSession()
        async with (
            Sandbox(SandboxConfiguration(backend=FakeBackend(session))) as sandbox,
            await sandbox.create(SandboxCreateRequest()) as instance,
        ):
            handle = await instance.start(request(_SLEEP))
            await session.started.wait()
            with pytest.raises(SandboxCapabilityError, match="pause"):
                await handle.pause()
            assert not handle.paused
            await handle.cancel(CancellationRequest())

    asyncio.run(check())


def _container(status: str) -> bytes:
    labels = {"io.isolattice.sandbox": _SANDBOX, "io.isolattice.execution": _EXECUTION}
    return json.dumps(
        {"Id": _CONTAINER, "Config": {"Labels": labels}, "State": {"Status": status}}
    ).encode()


class Engine:
    """Scripted engine CLI; ``statuses`` are returned by successive inspections."""

    def __init__(self, *statuses: str, failing: tuple[str, ...] = ()) -> None:
        self.statuses = list(statuses)
        self.failing = failing
        self.calls: list[str] = []

    def run(self, args: tuple[str, ...], accepted: tuple[int, ...]) -> _cli.CommandResult:
        verb = " ".join(args[:2]) if args[0] == "container" else args[0]
        self.calls.append(verb)
        if verb == "container inspect":
            status = self.statuses.pop(0) if len(self.statuses) > 1 else self.statuses[0]
            return _cli.CommandResult(_container(status), b"", 0)
        if verb == "ps":
            return _cli.CommandResult(_CONTAINER.encode(), b"", 0)
        code = 125 if verb in self.failing else 0
        if code not in accepted:
            raise _cli.CommandError(f"engine {verb} failed", possibly_accepted=True)
        return _cli.CommandResult(b"", b"", code)

    async def podman(
        self,
        engine: object,
        operation: str,
        *args: str,
        accepted: tuple[int, ...] = (0,),
        timeout: float | None = None,  # noqa: ASYNC109 - mirrors podman._invoke
    ) -> _cli.CommandResult:
        return self.run(args, accepted)

    async def docker(
        self, engine: object, operation: str, *args: str, accepted: tuple[int, ...] = (0,)
    ) -> tuple[bytes, int]:
        result = self.run(args, accepted)
        return result.stdout, result.returncode


def _boundary() -> Boundary:
    return Boundary(_CONTAINER, "name", _SANDBOX, _EXECUTION, start_requested=True)


def _podman(
    monkeypatch: pytest.MonkeyPatch, fake: Engine, *, rootless: bool = True, cgroup: str = "v2"
) -> podman._PodmanSession:
    monkeypatch.setattr(podman, "_invoke", fake.podman)
    engine = podman._Engine(
        "podman", "test", 5.0, "a" * 64, frozenset(), rootless=rootless, cgroup_version=cgroup
    )
    return podman._PodmanSession(engine, sandbox_id=_SANDBOX)


def _docker(
    monkeypatch: pytest.MonkeyPatch, fake: Engine, *, rootless: bool = True, cgroup_v2: bool = True
) -> docker._DockerSession:
    monkeypatch.setattr(docker, "_invoke", fake.docker)
    engine = docker._Engine(
        "docker", "unix:///test", 5.0, "a" * 64, (), rootless, cgroup_v2, "Docker Engine 28"
    )
    return docker._DockerSession(engine, docker._Limits(), None)


_SESSIONS = pytest.mark.parametrize("make", [_podman, _docker], ids=["podman", "docker"])


@_SESSIONS
def test_engine_pause_and_resume_verify_the_container_state(
    monkeypatch: pytest.MonkeyPatch, make: Callable[..., podman._PodmanSession]
) -> None:
    fake = Engine("running", "paused", "running")
    session = make(monkeypatch, fake)
    asyncio.run(session.pause_boundary(_boundary()))
    asyncio.run(session.resume_boundary(_boundary()))
    assert fake.calls == [
        "container inspect",
        "pause",
        "container inspect",
        "unpause",
        "container inspect",
    ]


@_SESSIONS
def test_engine_pause_refuses_a_container_that_is_not_running(
    monkeypatch: pytest.MonkeyPatch, make: Callable[..., podman._PodmanSession]
) -> None:
    fake = Engine("exited")
    with pytest.raises(SandboxExecutionError, match="only a running"):
        asyncio.run(make(monkeypatch, fake).pause_boundary(_boundary()))
    assert "pause" not in fake.calls


@_SESSIONS
def test_unverified_pause_is_resumed_and_reported(
    monkeypatch: pytest.MonkeyPatch, make: Callable[..., podman._PodmanSession]
) -> None:
    fake = Engine("running", "running")
    session = make(monkeypatch, fake)
    with pytest.raises(SandboxBackendError, match="did not pause"):
        asyncio.run(session.pause_boundary(_boundary()))
    assert fake.calls[-1] in ("unpause", "container inspect")
    assert "unpause" in fake.calls
    assert not session._paused


@_SESSIONS
def test_unverified_resume_raises_and_stays_paused(
    monkeypatch: pytest.MonkeyPatch, make: Callable[..., podman._PodmanSession]
) -> None:
    fake = Engine("running", "paused", "paused", failing=("unpause",))
    session = make(monkeypatch, fake)
    asyncio.run(session.pause_boundary(_boundary()))
    with pytest.raises(SandboxBackendError, match="unpause"):
        asyncio.run(session.resume_boundary(_boundary()))
    assert _CONTAINER in session._paused


@pytest.mark.parametrize(
    ("make", "kwargs"),
    [
        (_podman, {"rootless": True, "cgroup": "v1"}),
        (_docker, {"rootless": True, "cgroup_v2": False}),
    ],
    ids=["podman", "docker"],
)
def test_rootless_engines_without_cgroup_v2_refuse_to_pause(
    monkeypatch: pytest.MonkeyPatch,
    make: Callable[..., podman._PodmanSession],
    kwargs: dict[str, object],
) -> None:
    fake = Engine("running")
    with pytest.raises(SandboxCapabilityError, match="cgroup v2"):
        asyncio.run(make(monkeypatch, fake, **kwargs).pause_boundary(_boundary()))
    assert fake.calls == []


def test_engine_pause_evidence_follows_cgroup_version_and_rootlessness() -> None:
    def state(rootless: bool, cgroup: str) -> CapabilityState:
        engine = podman._Engine(
            "podman", "test", 5.0, "a" * 64, frozenset(), rootless=rootless, cgroup_version=cgroup
        )
        return podman._report(True, engine=engine).capabilities[Capability.PAUSE].state

    assert state(True, "v2") is CapabilityState.SUPPORTED
    assert state(False, "v1") is CapabilityState.SUPPORTED
    assert state(True, "v1") is CapabilityState.UNSUPPORTED
    assert podman._report(False).capabilities[Capability.PAUSE].state is (
        CapabilityState.UNSUPPORTED
    )


class RecordingTermination:
    def __init__(self, fake: Engine) -> None:
        self.fake = fake
        self.progress: TerminationProgress | None = None

    async def __call__(self, request: DriverTerminationRequest, /) -> TerminationReport:
        self.fake.calls.append("terminate")
        self.progress = request.progress
        return TerminationReport(request.driver.boundary_id, 1, 1, "terminated", True)


@pytest.mark.parametrize(("make", "module"), [(_podman, podman), (_docker, docker)])
@pytest.mark.parametrize("resume_fails", [False, True])
def test_termination_resumes_a_paused_container_first(
    monkeypatch: pytest.MonkeyPatch,
    make: Callable[..., podman._PodmanSession],
    module: object,
    resume_fails: bool,
) -> None:
    fake = Engine("running", "paused", failing=("unpause",) if resume_fails else ())
    session = make(monkeypatch, fake)
    recorder = RecordingTermination(fake)
    boundary = _boundary()
    monkeypatch.setattr(module, "terminate_boundary", recorder)
    asyncio.run(session.pause_boundary(boundary))
    fake.calls.clear()
    report = asyncio.run(
        session.terminate(
            BoundaryTerminationRequest(boundary, TerminationPolicy(), asyncio.Event())
        )
    )
    assert fake.calls[0] == "unpause"
    assert fake.calls[-1] == "terminate"
    assert not session._paused
    assert recorder.progress is boundary.termination_progress
    assert any("could not be resumed" in note for note in report.notes) is resume_fails


def _leaf(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, stuck: bool = False) -> Path:
    """A directory that mimics a cgroup leaf's freeze interface."""
    leaf = tmp_path / "x-leaf"
    leaf.mkdir()
    (leaf / "cgroup.freeze").write_text("0", encoding="ascii")
    (leaf / "cgroup.events").write_text("populated 1\nfrozen 0\n", encoding="ascii")
    write = linux._write

    def kernel(path: Path, value: str) -> None:
        write(path, value)
        if path.name == "cgroup.freeze" and not stuck:
            events = f"populated 1\nfrozen {value}\n"
            (path.parent / "cgroup.events").write_text(events, encoding="ascii")

    monkeypatch.setattr(linux, "_write", kernel)
    monkeypatch.setattr(linux, "_FREEZE_TIMEOUT", 0.05)
    return leaf


def _linux_session(leaf: Path) -> linux._LinuxSession:
    session = linux._LinuxSession(
        cgroup_root=leaf.parent,
        read_only_paths=(),
        state_directory=None,
        limits=linux._Limits(),
        scratch_bytes=None,
        landlock_abi=1,
        startup_timeout=1.0,
        helper_interpreter="python",
    )
    session._leaves[_CONTAINER] = leaf
    return session


def test_linux_freeze_and_thaw_wait_for_the_frozen_event(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    leaf = _leaf(tmp_path, monkeypatch)
    session = _linux_session(leaf)
    asyncio.run(session.pause_boundary(_boundary()))
    assert linux._frozen(leaf)
    assert _CONTAINER in session._paused
    asyncio.run(session.resume_boundary(_boundary()))
    assert not linux._frozen(leaf)
    assert not session._paused


def test_linux_freeze_that_never_completes_is_thawed_and_reported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    leaf = _leaf(tmp_path, monkeypatch, stuck=True)
    session = _linux_session(leaf)
    with pytest.raises(SandboxBackendError, match="did not freeze"):
        asyncio.run(session.pause_boundary(_boundary()))
    assert (leaf / "cgroup.freeze").read_text(encoding="ascii") == "0"
    assert not session._paused


def test_linux_pause_refuses_an_unowned_boundary(tmp_path: Path) -> None:
    session = _linux_session(tmp_path)
    session._leaves.clear()
    with pytest.raises(SandboxBackendError, match="not owned"):
        asyncio.run(session.pause_boundary(_boundary()))


def test_linux_termination_thaws_a_frozen_leaf_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    leaf = _leaf(tmp_path, monkeypatch)
    session = _linux_session(leaf)
    order: list[str] = []
    progress_seen: list[TerminationProgress | None] = []

    async def terminate(request: DriverTerminationRequest, /) -> TerminationReport:
        order.append("frozen" if linux._frozen(leaf) else "thawed")
        progress_seen.append(request.progress)
        return TerminationReport(request.driver.boundary_id, 1, 1, "terminated", True)

    boundary = _boundary()
    monkeypatch.setattr(linux, "terminate_boundary", terminate)
    asyncio.run(session.pause_boundary(boundary))
    asyncio.run(
        session.terminate(
            BoundaryTerminationRequest(boundary, TerminationPolicy(), asyncio.Event())
        )
    )
    assert order == ["thawed"]
    assert progress_seen == [boundary.termination_progress]
    assert not session._paused


@pytest.mark.parametrize(
    "report",
    [
        lambda: docker._report(False),
        lambda: podman._report(False),
    ],
)
def test_unavailable_engines_do_not_claim_pause(
    report: Callable[[], BackendReport],
) -> None:
    evidence = report().capabilities[Capability.PAUSE]
    assert evidence.state is CapabilityState.UNSUPPORTED
