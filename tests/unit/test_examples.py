"""Example presentation logic; live execution is tested separately."""

from __future__ import annotations

import asyncio
import runpy
from pathlib import Path
from types import FunctionType
from typing import TYPE_CHECKING

import pytest

from isolattice import (
    CancellationRequest,
    ExecutionRequest,
    OutputChunk,
    SandboxCreateRequest,
    TerminationReport,
)

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Callable


def test_code_runner_stderr_allows_only_expected_redacted_refusals(
    unexpected_example_stderr: Callable[[str, bytes], list[bytes]],
) -> None:
    filename = "podman_code_runner_service.py"
    refusal = b"remote session preparation " + b"a" * 32 + b" failed: SandboxCapabilityError"
    expected = b"\n".join([refusal] * 3)
    assert not unexpected_example_stderr(filename, expected)
    assert unexpected_example_stderr("another_example.py", expected) == [refusal] * 3
    unexpected = refusal + b": sensitive detail"
    assert unexpected_example_stderr(filename, expected + b"\n" + unexpected) == [unexpected]
    for count in (2, 4):
        with pytest.raises(AssertionError):
            unexpected_example_stderr(filename, b"\n".join([refusal] * count))


@pytest.mark.parametrize(
    ("chunks", "ready"),
    [
        (
            [
                OutputChunk("stdout", b"R"),
                OutputChunk("stdout", b"EA"),
                OutputChunk("stdout", b"DY\n"),
            ],
            True,
        ),
        ([OutputChunk("stderr", b"READY\n"), OutputChunk("stdout", b"ENDED\n")], False),
        ([], False),
    ],
)
def test_stream_example_handles_fragmented_readiness_and_eof(
    chunks: list[OutputChunk], ready: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Handle:
        cancelled = False
        stream_closed = False

        async def output(self) -> AsyncGenerator[OutputChunk, None]:
            try:
                for chunk in chunks:
                    yield chunk
            finally:
                self.stream_closed = True

        async def cancel(self, request: CancellationRequest, /) -> TerminationReport:
            assert isinstance(request, CancellationRequest)
            assert request.force
            self.cancelled = True
            return TerminationReport("test", 1, 2, "terminated", True)

    handle = Handle()

    class Instance:
        async def __aenter__(self) -> Instance:
            return self

        async def __aexit__(self, *args: object) -> None:
            pass

        async def start(self, request: ExecutionRequest) -> Handle:
            return handle

    class Owner:
        async def __aenter__(self) -> Owner:
            return self

        async def __aexit__(self, *args: object) -> None:
            pass

        async def create(self, request: SandboxCreateRequest) -> Instance:
            assert isinstance(request, SandboxCreateRequest)
            return Instance()

    def owner(configuration: object, /) -> Owner:
        return Owner()

    script = (
        Path(__file__).resolve().parents[2]
        / "examples"
        / "06-async-and-cancellation"
        / "podman_stream_cancel.py"
    )
    namespace = runpy.run_path(str(script))
    main = namespace["main"]
    assert isinstance(main, FunctionType)
    monkeypatch.setitem(main.__globals__, "Sandbox", owner)
    if ready:
        asyncio.run(main("uncontacted", "uncontacted"))
    else:
        with pytest.raises(RuntimeError, match="readiness"):
            asyncio.run(main("uncontacted", "uncontacted"))
    assert handle.cancelled is ready
    assert handle.stream_closed


def test_every_example_belongs_to_a_live_tested_backend() -> None:
    root = Path(__file__).resolve().parents[2] / "examples"
    examples = sorted(root.rglob("*.py"))
    assert examples
    for example in examples:
        assert example.name.startswith(
            ("podman_", "windows_", "linux_", "macos_", "docker_", "kubernetes_", "platform_")
        ), example
    # A platform_ example probes every native backend, so each native live suite runs it.
    tests = Path(__file__).resolve().parents[1] / "integration"
    for example in (item for item in examples if item.name.startswith("platform_")):
        for suite in ("test_windows_backend.py", "test_macos_backend.py", "test_linux_backend.py"):
            assert example.name in (tests / suite).read_text(encoding="utf-8"), (example, suite)
