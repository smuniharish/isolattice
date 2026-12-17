"""Live tests for the native macOS Seatbelt backend.

They run automatically on macOS and exercise the real ``sandbox_init`` profile,
the trusted launcher and verified termination::

    python -m pytest tests/integration/test_macos_backend.py
"""

import asyncio
import os
import subprocess
import sys
import textwrap
import time
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from isolattice import (
    CancellationRequest,
    Capability,
    CapabilityState,
    ExecutionRequest,
    LocalArtifactStore,
    LocalArtifactStoreConfiguration,
    MacOSSeatbeltBackend,
    MacOSSeatbeltBackendConfiguration,
    NetworkAccess,
    Sandbox,
    SandboxCapabilityError,
    SandboxConfiguration,
    SandboxCreateRequest,
    SandboxExecutionError,
    SandboxPolicy,
    SandboxTimeoutError,
    SnapshotRequest,
    TerminationPolicy,
)
from isolattice.backends.macos import DEFAULT_READ_ONLY_PATHS

pytestmark = pytest.mark.skipif(sys.platform != "darwin", reason="requires macOS")

# The signal module lacks SIGKILL on Windows, where these tests are type-checked.
SIGKILL = 9

ROOT = Path(__file__).resolve().parents[2]
PREFIX = os.path.realpath(sys.base_prefix)
PYTHON = os.path.realpath(getattr(sys, "_base_executable", sys.executable))


def policy(**overrides: Any) -> SandboxPolicy:
    base = SandboxPolicy(
        execution_timeout=30,
        termination=TerminationPolicy(
            graceful_timeout=2, verification_interval=0.05, retry_delay=0.05
        ),
    )
    return replace(base, **overrides)


def python(code: str, **options: Any) -> ExecutionRequest:
    return ExecutionRequest(argv=(PYTHON, "-I", "-S", "-c", textwrap.dedent(code)), **options)


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def wait_until_gone(pid: int, seconds: float = 10) -> bool:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if not alive(pid):
            return True
        time.sleep(0.05)
    return False


@pytest.fixture
def state(tmp_path: Path) -> Path:
    directory = tmp_path / "state"
    directory.mkdir()
    return directory


@pytest.fixture
def backend(state: Path) -> MacOSSeatbeltBackend:
    return MacOSSeatbeltBackend(
        MacOSSeatbeltBackendConfiguration(
            read_only_paths=(*DEFAULT_READ_ONLY_PATHS, PREFIX), state_directory=state
        )
    )


def test_discovery_verifies_the_profile_on_this_host(backend: MacOSSeatbeltBackend) -> None:
    report = asyncio.run(backend.discover())
    assert report.available, report.error
    assert report.name == "macos-seatbelt"
    for capability in (
        Capability.FILESYSTEM_ISOLATION,
        Capability.NETWORK_ISOLATION,
        Capability.VERIFIED_TERMINATION,
        Capability.ENVIRONMENT_ISOLATION,
        Capability.PROCESS_LIMIT,
        Capability.SNAPSHOTS,
        Capability.WORKSPACE,
    ):
        assert report.capabilities[capability].state is CapabilityState.SUPPORTED, capability
    assert report.capabilities[Capability.PROCESS_ISOLATION].state is CapabilityState.LIMITED
    assert report.capabilities[Capability.CHECKPOINTS].state is CapabilityState.UNSUPPORTED


def test_commands_exit_codes_stdin_and_environment(backend: MacOSSeatbeltBackend) -> None:
    async def check() -> None:
        async with (
            Sandbox(SandboxConfiguration(backend=backend)) as sandbox,
            await sandbox.create(SandboxCreateRequest(policy=policy())) as instance,
        ):
            echoed = await instance.run(ExecutionRequest(argv=("echo", "hello")))
            failed = await instance.run(ExecutionRequest(argv=("/bin/sh", "-c", "exit 3")))
            piped = await instance.run(ExecutionRequest(argv=("/bin/cat",), stdin=b"in\n"))
            environment = await instance.run(
                ExecutionRequest(argv=("/usr/bin/env",), environment={"GREETING": "hi"})
            )
            killed = await instance.run(ExecutionRequest(argv=("/bin/sh", "-c", "kill -9 $$")))
        assert (echoed.exit_code, echoed.stdout) == (0, b"hello\n")
        assert failed.exit_code == 3
        assert piped.stdout == b"in\n"
        variables = dict(line.split("=", 1) for line in environment.stdout.decode().splitlines())
        assert set(variables) == {"PATH", "TMPDIR", "GREETING"}
        assert variables["GREETING"] == "hi"
        assert killed.exit_code == -SIGKILL
        assert echoed.termination.resources_released

    asyncio.run(check())


def test_profile_denies_host_access(backend: MacOSSeatbeltBackend, tmp_path: Path) -> None:
    secret = tmp_path / "secret"
    secret.write_text("secret")
    outside = tmp_path / "outside"
    home_file = Path.home() / f".isolattice-probe-{os.getpid()}"
    code = f"""
        import os, socket, subprocess, tempfile
        def denied(operation):
            try:
                operation()
            except PermissionError:
                return "denied"
            except OSError as error:
                return f"errno {{error.errno}}"
            return "allowed"
        def connect():
            with socket.socket() as connection:
                connection.settimeout(2)
                connection.connect(("1.1.1.1", 53))
        print("read", denied(lambda: open({str(secret)!r}).read()))
        print("write", denied(lambda: open({str(outside)!r}, "w").close()))
        print("home", denied(lambda: os.listdir({str(Path.home())!r})))
        print("network", denied(connect))
        print("fork", denied(os.fork))
        print("subprocess", denied(lambda: subprocess.run(["/usr/bin/true"])))
        print("signal", denied(lambda: os.kill(os.getppid(), 0)))
        print("home write", denied(lambda: open({str(home_file)!r}, "x").close()))
        with tempfile.NamedTemporaryFile() as handle:
            print("tmp", handle.name.startswith(os.environ["TMPDIR"]))
        """

    async def check() -> None:
        async with (
            Sandbox(SandboxConfiguration(backend=backend)) as sandbox,
            await sandbox.create(SandboxCreateRequest(policy=policy())) as instance,
        ):
            result = await instance.run(python(code))
        assert result.exit_code == 0, result.stderr
        assert result.stdout.decode().splitlines() == [
            "read denied",
            "write denied",
            "home denied",
            "network denied",
            "fork denied",
            "subprocess denied",
            "signal denied",
            "home write denied",
            "tmp True",
        ]
        assert not outside.exists()
        assert not home_file.exists()

    asyncio.run(check())


def test_executables_outside_the_read_paths_are_rejected(
    backend: MacOSSeatbeltBackend, state: Path
) -> None:
    real_state = os.path.realpath(state)

    async def check() -> None:
        async with (
            Sandbox(SandboxConfiguration(backend=backend)) as sandbox,
            await sandbox.create(SandboxCreateRequest(policy=policy(workspace=True))) as instance,
        ):
            created = await instance.run(
                python(
                    "import os; open('tool', 'w').write('#!/bin/sh\\n'); "
                    "os.chmod('tool', 0o700); print(os.path.realpath('tool'))",
                    cwd="/workspace",
                )
            )
            tool = created.stdout.decode().strip()
            assert Path(tool).is_relative_to(real_state)
            with pytest.raises(SandboxExecutionError, match="outside the read-only paths"):
                await instance.run(ExecutionRequest(argv=(tool,), cwd="/workspace"))
            with pytest.raises(SandboxExecutionError, match="not found"):
                await instance.run(ExecutionRequest(argv=("/missing/program",)))

    asyncio.run(check())


def test_timeout_graceful_and_forced_termination(backend: MacOSSeatbeltBackend) -> None:
    graceful_code = """
        import signal, sys, time
        def stop(*_):
            print("graceful", flush=True)
            sys.exit(0)
        signal.signal(signal.SIGTERM, stop)
        print("ready", flush=True)
        while True:
            time.sleep(0.1)
        """
    stubborn_code = """
        import signal, time
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        print("ready", flush=True)
        time.sleep(300)
        """

    async def check() -> None:
        async with (
            Sandbox(SandboxConfiguration(backend=backend)) as sandbox,
            await sandbox.create(SandboxCreateRequest(policy=policy())) as instance,
        ):
            with pytest.raises(SandboxTimeoutError) as raised:
                await instance.run(ExecutionRequest(argv=("/bin/sleep", "300"), timeout=1))
            report = raised.value.report
            assert report is not None
            assert report.resources_released
            assert report.state == "terminated"

            graceful = await instance.start(python(graceful_code))
            output = graceful.output()
            assert (await anext(output)).data == b"ready\n"
            cancelled = await graceful.cancel(CancellationRequest())
            assert cancelled is not None
            assert cancelled.resources_released
            assert not any("SIGKILL" in note for note in cancelled.notes), cancelled.notes
            await output.aclose()

            stubborn = await instance.start(python(stubborn_code))
            output = stubborn.output()
            await anext(output)
            escalated = await stubborn.cancel(CancellationRequest())
            assert escalated is not None
            assert escalated.resources_released
            assert any("SIGKILL" in note for note in escalated.notes), escalated.notes
            await output.aclose()

            forced = await instance.start(python(stubborn_code))
            output = forced.output()
            await anext(output)
            killed = await forced.cancel(CancellationRequest(force=True))
            assert killed is not None
            assert killed.resources_released
            await output.aclose()

    asyncio.run(check())


def test_orphaned_workload_is_killed_by_verified_identity(
    backend: MacOSSeatbeltBackend,
) -> None:
    code = """
        import os, signal, time
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        print(os.getpid(), os.getppid(), flush=True)
        time.sleep(300)
        """

    async def check() -> None:
        async with (
            Sandbox(SandboxConfiguration(backend=backend)) as sandbox,
            await sandbox.create(SandboxCreateRequest(policy=policy())) as instance,
        ):
            handle = await instance.start(python(code))
            output = handle.output()
            workload, launcher = (int(item) for item in (await anext(output)).data.split())
            os.kill(launcher, SIGKILL)
            assert alive(workload)
            report = await handle.cancel(CancellationRequest(force=True))
            assert report is not None
            assert report.resources_released
            assert wait_until_gone(workload)
            await output.aclose()

    asyncio.run(check())


def test_caller_crash_kills_the_workload(state: Path) -> None:
    driver = textwrap.dedent(
        f"""
        import asyncio
        from isolattice import (
            ExecutionRequest, MacOSSeatbeltBackend, MacOSSeatbeltBackendConfiguration, Sandbox,
            SandboxConfiguration,
            SandboxCreateRequest,
        )
        from isolattice.backends.macos import DEFAULT_READ_ONLY_PATHS
        async def main():
            backend = MacOSSeatbeltBackend(MacOSSeatbeltBackendConfiguration(
                read_only_paths=(*DEFAULT_READ_ONLY_PATHS, {PREFIX!r}),
                state_directory={str(state)!r},
            ))
            sandbox = Sandbox(SandboxConfiguration(backend=backend))
            instance = await sandbox.create(SandboxCreateRequest())
            handle = await instance.start(ExecutionRequest(argv=(
                {PYTHON!r}, "-I", "-S", "-c",
                "import os, time; print(os.getpid(), flush=True); time.sleep(300)")))
            async for chunk in handle.output():
                print(chunk.data.decode().strip(), flush=True)
                await asyncio.sleep(300)
        asyncio.run(main())
        """
    )
    environment = dict(os.environ, PYTHONPATH=str(ROOT / "src"))
    with subprocess.Popen(
        [sys.executable, "-c", driver], stdout=subprocess.PIPE, env=environment
    ) as process:
        try:
            assert process.stdout is not None
            workload = int(process.stdout.readline())
            assert alive(workload)
            process.kill()
            process.wait()
            assert wait_until_gone(workload), "the lifeline must kill the workload"
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()


def test_sigterm_shutdown_stops_and_verifies_the_workload(state: Path) -> None:
    driver = textwrap.dedent(
        f"""
        import asyncio, signal
        from isolattice import (
            ExecutionRequest, MacOSSeatbeltBackend, MacOSSeatbeltBackendConfiguration, Sandbox,
            SandboxConfiguration,
            SandboxCreateRequest,
            shutdown_on_signals,
        )
        from isolattice.backends.macos import DEFAULT_READ_ONLY_PATHS
        async def main():
            backend = MacOSSeatbeltBackend(MacOSSeatbeltBackendConfiguration(
                read_only_paths=(*DEFAULT_READ_ONLY_PATHS, {PREFIX!r}),
                state_directory={str(state)!r},
            ))
            async with (
                shutdown_on_signals() as shutdown,
                Sandbox(SandboxConfiguration(backend=backend)) as sandbox,
                await sandbox.create(SandboxCreateRequest()) as instance,
            ):
                handle = await instance.start(ExecutionRequest(argv=(
                    {PYTHON!r}, "-I", "-S", "-c",
                    "import os, time; print(os.getpid(), flush=True); time.sleep(300)")))
                output = handle.output()
                chunk = await anext(output)
                await output.aclose()
                print(chunk.data.decode().strip(), flush=True)
                await handle.wait()
            print(shutdown.received.name, flush=True)
        asyncio.run(main())
        """
    )
    environment = dict(os.environ, PYTHONPATH=str(ROOT / "src"))
    with subprocess.Popen(
        [sys.executable, "-c", driver],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=environment,
    ) as process:
        try:
            assert process.stdout is not None
            workload = int(process.stdout.readline())
            assert alive(workload)
            process.send_signal(15)  # SIGTERM
            stdout, stderr = process.communicate(timeout=60)
            assert process.returncode == 0, stderr
            assert stdout.decode().strip() == "SIGTERM"
            assert not alive(workload), "cleanup must finish before the driver exits"
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()


def test_workspace_persists_and_snapshots_restore(
    backend: MacOSSeatbeltBackend, state: Path, tmp_path: Path
) -> None:
    key = "workspace.tar"
    workspace = policy(workspace=True, required_capabilities=(Capability.SNAPSHOTS,))
    (tmp_path / "artifacts").mkdir()
    store = LocalArtifactStore(LocalArtifactStoreConfiguration(tmp_path / "artifacts"))

    async def check() -> None:
        async with Sandbox(SandboxConfiguration(backend=backend, artifact_store=store)) as sandbox:
            async with await sandbox.create(SandboxCreateRequest(policy=workspace)) as first:
                assert first.workspace_path == "/workspace"
                await first.run(
                    python(
                        "import os; os.mkdir('d'); open('d/file', 'w').write('one\\n'); "
                        "os.symlink('d/file', 'link')",
                        cwd="/workspace",
                    )
                )
                again = await first.run(
                    ExecutionRequest(argv=("/bin/cat", "link"), cwd="/workspace")
                )
                manifest = await first.snapshot(SnapshotRequest(key))
            async with await sandbox.create(
                SandboxCreateRequest(policy=workspace, workspace_snapshot=key)
            ) as second:
                restored = await second.run(
                    python(
                        "import os; print(open('d/file').read(), end=''); "
                        "print(os.readlink('link'))",
                        cwd="/workspace",
                    )
                )
        assert again.stdout == b"one\n"
        assert manifest.backend == "macos-seatbelt"
        assert restored.stdout == b"one\nd/file\n"

    asyncio.run(check())
    assert list(state.iterdir()) == []


def test_unenforceable_policies_fail_closed(backend: MacOSSeatbeltBackend) -> None:
    async def check() -> None:
        async with Sandbox(SandboxConfiguration(backend=backend)) as sandbox:
            for bad, message in (
                (policy(network=NetworkAccess.ENABLED), "network=NONE"),
                (policy(read_only_root=False), "read-only host"),
                (policy(memory_bytes=1 << 30), "memory_bytes"),
                (policy(required_capabilities=(Capability.CHECKPOINTS,)), "checkpoints"),
                (policy(required_capabilities=(Capability.MEMORY_LIMIT,)), "memory"),
            ):
                with pytest.raises(SandboxCapabilityError, match=message):
                    await sandbox.create(SandboxCreateRequest(policy=bad))

    asyncio.run(check())


EXAMPLES = [
    (
        "08-native-backends",
        "macos_seatbelt.py",
        (
            "Backend: macos-seatbelt (available: True)",
            "Filesystem: host home and outside writes denied",
            "Network: blocked",
            "Processes: fork denied",
            "Timeout cleanup: terminated",
            "Workspace snapshot: restored into a new instance",
            "Required memory limit: rejected",
        ),
    ),
]


def test_every_macos_example_has_a_live_test_case() -> None:
    expected = {ROOT / "examples" / directory / name for directory, name, _ in EXAMPLES}
    assert set((ROOT / "examples").rglob("macos_*.py")) == expected


@pytest.mark.parametrize(("directory", "filename", "expected"), EXAMPLES)
def test_macos_examples(directory: str, filename: str, expected: tuple[str, ...]) -> None:
    completed = subprocess.run(
        [sys.executable, str(ROOT / "examples" / directory / filename)],
        capture_output=True,
        timeout=120,
        env=dict(os.environ, PYTHONPATH=str(ROOT / "src")),
        check=False,
    )
    assert completed.returncode == 0, completed
    assert completed.stderr == b"", completed.stderr
    for text in expected:
        assert text in completed.stdout.decode()


PLATFORM_REPORT = ROOT / "examples" / "19-platform-specific" / "platform_report.py"


@pytest.mark.parametrize(("required", "status"), [("macos-seatbelt", 0), ("windows-job", 1)])
def test_platform_report_gates_on_discovered_evidence(required: str, status: int) -> None:
    completed = subprocess.run(
        [sys.executable, str(PLATFORM_REPORT), "--require", required],
        capture_output=True,
        timeout=120,
        env=dict(os.environ, PYTHONPATH=str(ROOT / "src")),
        check=False,
    )
    assert completed.returncode == status, completed
    stdout = completed.stdout.decode()
    assert "macos-seatbelt: available=True (" in stdout
    if status == 0:
        assert completed.stderr == b"", completed.stderr
        assert f"Required backends available: {required}" in stdout
    else:
        assert completed.stderr.decode().strip() == f"required backend unavailable: {required}"
