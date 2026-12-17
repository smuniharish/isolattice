"""Opt-in real-engine tests; a skipped test is not enforcement evidence."""

import asyncio
import contextlib
import os
import shutil
import sys
import tempfile
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from isolattice import (
    BindMount,
    CancellationRequest,
    Capability,
    CapabilityState,
    ExecutionRequest,
    NetworkAccess,
    PodmanBackend,
    PodmanBackendConfiguration,
    Sandbox,
    SandboxBackendError,
    SandboxCapabilityError,
    SandboxConfiguration,
    SandboxCreateRequest,
    SandboxPolicy,
    SandboxTimeoutError,
    TerminationPolicy,
    TerminationVerificationError,
)
from isolattice._async import raise_combined, settle
from isolattice.backends import podman
from isolattice.backends._cli import CommandResult

pytestmark = pytest.mark.podman


async def command(
    *args: str,
    environment: dict[str, str] | None = None,
    timeout: float = 30,  # noqa: ASYNC109 - also bounds killing the client
) -> tuple[int, bytes, bytes]:
    process = await asyncio.create_subprocess_exec(
        *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, env=environment
    )
    communication = asyncio.create_task(process.communicate())
    try:
        async with asyncio.timeout(timeout):
            stdout, stderr = await asyncio.shield(communication)
    except BaseException as error:

        async def cleanup() -> None:
            if process.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    process.kill()
            async with asyncio.timeout(5):
                await communication

        outcome = await settle(asyncio.create_task(cleanup()))
        raise_combined("test client and cleanup failed", error, outcome.error, outcome.interrupted)
        raise AssertionError("unreachable") from None
    assert process.returncode is not None
    return process.returncode, stdout, stderr


def fast_termination() -> TerminationPolicy:
    return TerminationPolicy(
        graceful_timeout=0.2,
        force_timeout=4,
        verification_interval=0.1,
        retry_delay=0.1,
        total_timeout=45,
    )


def test_real_restricted_execution_io_and_cleanup(
    podman_config: tuple[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    connection, image = podman_config
    monkeypatch.setenv("ISOLATTICE_HOST_SECRET", f"host-only-{uuid.uuid4().hex}")

    async def check() -> None:
        backend = PodmanBackend(PodmanBackendConfiguration(connection=connection, image=image))
        policy = SandboxPolicy(execution_timeout=60, termination=fast_termination())
        script = (
            'printf "USER=%s\\n" "$(id -u)"; '
            'IFS= read -r line; printf "INPUT=%s\\n" "$line"; '
            'printf "EXPLICIT=%s\\n" "$ISOLATTICE_EXPLICIT"; '
            'printf "HOST_SECRET=%s\\n" "${ISOLATTICE_HOST_SECRET-unset}"; '
            "if touch /isolattice-readonly-probe 2>/dev/null; "
            "then echo WRITE_ALLOWED; else echo WRITE_DENIED; fi; "
            "routes=$(/sbin/ip route) || exit 98; "
            'if [ -z "$routes" ]; then echo NO_ROUTE; else echo HAS_ROUTE; fi; '
            """awk '/^CapEff:/ { print "CAPS=" $2 }' /proc/self/status; """
            "printf warning >&2; exit 7"
        )
        async with Sandbox(SandboxConfiguration(backend=backend)) as sandbox:
            (report,) = await sandbox.discover()
            assert report.available, report.error
            assert (
                report.capabilities[Capability.PROCESS_ISOLATION].state is CapabilityState.LIMITED
            )
            assert (
                report.capabilities[Capability.RESOURCE_LIMITS].state
                is not CapabilityState.SUPPORTED
            )
            async with await sandbox.create(SandboxCreateRequest(policy=policy)) as instance:
                result = await instance.run(
                    ExecutionRequest(
                        argv=("/bin/sh", "-c", script),
                        stdin=b"provided-input\n",
                        environment={
                            "ISOLATTICE_EXPLICIT": "value=accepted",
                            "PATH": "/usr/sbin:/usr/bin:/sbin:/bin",
                        },
                    )
                )
                assert result.exit_code == 7
                assert b"USER=65534\n" in result.stdout
                assert b"INPUT=provided-input\n" in result.stdout
                assert b"EXPLICIT=value=accepted\n" in result.stdout
                assert b"HOST_SECRET=unset\n" in result.stdout
                assert b"WRITE_DENIED\n" in result.stdout
                assert b"NO_ROUTE\n" in result.stdout
                assert b"CAPS=0000000000000000\n" in result.stdout
                assert result.stderr == b"warning"
                assert result.termination.state == "terminated"
                assert result.termination.resources_released
                code, _, _ = await command(
                    "podman",
                    f"--connection={connection}",
                    "container",
                    "exists",
                    result.termination.boundary_id,
                )
                assert code == 1

    asyncio.run(check())


def test_real_concurrent_execution_and_bounded_capture(podman_config: tuple[str, str]) -> None:
    connection, image = podman_config

    async def check() -> None:
        backend = PodmanBackend(PodmanBackendConfiguration(connection=connection, image=image))
        policy = SandboxPolicy(
            execution_timeout=60,
            stdout_limit=128,
            stderr_limit=4,
            output_queue_chunks=1,
            termination=fast_termination(),
        )
        async with (
            Sandbox(SandboxConfiguration(backend=backend)) as sandbox,
            await sandbox.create(SandboxCreateRequest(policy=policy)) as instance,
            await sandbox.create(SandboxCreateRequest(policy=policy)) as separate_instance,
        ):
            large, other, separate = await asyncio.gather(
                instance.run(
                    ExecutionRequest(
                        argv=(
                            "/bin/sh",
                            "-c",
                            "head -c 100000 /dev/zero | tr '\\000' x; printf 123456 >&2",
                        ),
                        environment={"PATH": "/usr/bin:/bin"},
                    )
                ),
                instance.run(ExecutionRequest(argv=("/bin/sh", "-c", "printf independent"))),
                separate_instance.run(ExecutionRequest(argv=("/bin/sh", "-c", "printf separate"))),
            )
            assert large.exit_code == 0
            assert large.stdout == b"x" * 128
            assert large.stderr == b"1234"
            assert large.stdout_truncated
            assert large.stderr_truncated
            assert other.stdout == b"independent"
            assert separate.stdout == b"separate"
            assert separate.sandbox_id != other.sandbox_id
            assert large.termination.boundary_id != other.termination.boundary_id
            assert large.termination.resources_released
            assert other.termination.resources_released
            assert separate.termination.resources_released

    asyncio.run(check())


def test_real_forced_termination_of_parent_and_child(podman_config: tuple[str, str]) -> None:
    connection, image = podman_config
    machine = os.environ.get("ISOLATTICE_TEST_PODMAN_MACHINE")

    async def check() -> None:
        backend = PodmanBackend(PodmanBackendConfiguration(connection=connection, image=image))
        policy = SandboxPolicy(execution_timeout=60, termination=fast_termination())
        async with (
            Sandbox(SandboxConfiguration(backend=backend)) as sandbox,
            await sandbox.create(SandboxCreateRequest(policy=policy)) as instance,
        ):
            handle = await instance.start(
                ExecutionRequest(argv=("/bin/sh", "-c", "sleep 60 & echo READY; wait"))
            )
            stream = handle.output()
            try:
                async with asyncio.timeout(45):
                    while b"READY" not in (await anext(stream)).data:
                        pass
            finally:
                await stream.aclose()
            assert handle._boundary is not None
            boundary = handle._boundary.boundary_id
            code, top, _ = await command(
                "podman", f"--connection={connection}", "top", boundary, "hpid", "pid", "args"
            )
            assert code == 0
            lines = top.decode().splitlines()
            assert len(lines) >= 3
            host_pids = [line.split()[0] for line in lines[1:]]
            assert all(pid.isdecimal() for pid in host_pids)
            report = await handle.cancel(CancellationRequest(force=True))
            assert report is not None
            assert report.state == "terminated"
            assert report.resources_released
            code, _, _ = await command(
                "podman", f"--connection={connection}", "container", "exists", boundary
            )
            assert code == 1
            if machine:
                code, remaining, _ = await command(
                    "podman",
                    "machine",
                    "ssh",
                    machine,
                    "ps",
                    "-p",
                    ",".join(host_pids),
                    "-o",
                    "pid=,args=",
                )
                assert code in (0, 1)
                assert not remaining.strip(), "recorded engine-host processes still exist"

    asyncio.run(check())


def test_real_timeout_reports_verified_cleanup(podman_config: tuple[str, str]) -> None:
    connection, image = podman_config

    async def check() -> None:
        backend = PodmanBackend(PodmanBackendConfiguration(connection=connection, image=image))
        policy = SandboxPolicy(execution_timeout=12, termination=fast_termination())
        async with (
            Sandbox(SandboxConfiguration(backend=backend)) as sandbox,
            await sandbox.create(SandboxCreateRequest(policy=policy)) as instance,
        ):
            with pytest.raises(SandboxTimeoutError) as raised:
                await instance.run(
                    ExecutionRequest(argv=("/bin/sh", "-c", "trap '' TERM; sleep 60 & wait"))
                )
            report = raised.value.report
            assert report is not None
            assert report.state == "terminated"
            assert report.resources_released
            code, _, _ = await command(
                "podman",
                f"--connection={connection}",
                "container",
                "exists",
                report.boundary_id,
            )
            assert code == 1

    asyncio.run(check())


DETACHED_AND_RESPAWNING = (
    "setsid sh -c 'trap \"\" TERM; while :; do sleep 300 & wait; done' "
    "</dev/null >/dev/null 2>&1 & "
    "trap '' TERM; (while :; do sleep 300 & wait; done) & echo READY; wait"
)


def test_real_detached_and_respawning_descendants_are_removed(
    podman_config: tuple[str, str],
) -> None:
    connection, image = podman_config

    async def check() -> None:
        backend = PodmanBackend(PodmanBackendConfiguration(connection=connection, image=image))
        policy = SandboxPolicy(execution_timeout=60, termination=fast_termination())
        async with (
            Sandbox(SandboxConfiguration(backend=backend)) as sandbox,
            await sandbox.create(SandboxCreateRequest(policy=policy)) as instance,
        ):
            handle = await instance.start(
                ExecutionRequest(argv=("/bin/sh", "-c", DETACHED_AND_RESPAWNING))
            )
            stream = handle.output()
            try:
                async with asyncio.timeout(45):
                    while b"READY" not in (await anext(stream)).data:
                        pass
            finally:
                await stream.aclose()
            assert handle._boundary is not None
            boundary = handle._boundary.boundary_id
            code, top, _ = await command(
                "podman", f"--connection={connection}", "top", boundary, "pid", "args"
            )
            assert code == 0
            assert "setsid" in top.decode() or top.decode().count("sleep 300") >= 2, top
            report = await handle.cancel(CancellationRequest())
            assert report is not None
            assert report.state == "terminated"
            assert report.resources_released
            code, _, _ = await command(
                "podman", f"--connection={connection}", "container", "exists", boundary
            )
            assert code == 1

    asyncio.run(check())


def test_unavailable_explicit_connection_does_not_fall_back(podman_config: tuple[str, str]) -> None:
    _, image = podman_config

    async def check() -> None:
        backend = PodmanBackend(
            PodmanBackendConfiguration(
                connection=f"isolattice-missing-{uuid.uuid4().hex}", image=image
            )
        )
        report = await backend.discover()
        assert not report.available
        assert report.error
        async with Sandbox(SandboxConfiguration(backend=backend)) as sandbox:
            with pytest.raises(SandboxBackendError):
                await sandbox.create(SandboxCreateRequest(policy=SandboxPolicy()))

    asyncio.run(check())


EXAMPLE_CASES = [
    (
        "01-getting-started",
        "podman_hello.py",
        ("Hello from Isolattice", "Owned container released: True"),
        "podman",
    ),
    (
        "02-execution",
        "podman_scripts.py",
        (
            "Script output: args=two words|$(touch /tmp/pwned) mode=demo",
            "Arguments passed without shell re-parsing: True",
            "Non-allowlisted host variable forwarded: False",
        ),
        "podman",
    ),
    (
        "02-execution",
        "podman_io.py",
        (
            "stdin/environment/cwd: verified",
            "Bounded capture: abcdefgh",
            "Concurrent boundaries: distinct",
            "Owned container released: True",
        ),
        "podman",
    ),
    (
        "05-process-lifecycle",
        "podman_pause_resume.py",
        (
            "Paused: True",
            "Output while paused: 0 lines",
            "Resumed and progressing: True",
            "Terminated while paused: terminated",
            "Owned container released: True",
            "Pause events recorded: True",
            "Resume events recorded: True",
        ),
        "podman",
    ),
    (
        "05-process-lifecycle",
        "podman_pool_supervisor.py",
        (
            "Pool size: 2",
            "Results in request order: True",
            "Every pooled execution released: True",
            "Supervised output: succeeded on attempt 3",
            "Restarts: 2",
            "Failed exit codes: [75, 75]",
            "Restart events recorded: 2",
        ),
        "podman",
    ),
    (
        "04-resource-management",
        "podman_limits.py",
        (
            "Kernel memory.max: 67108864",
            "Kernel memory.swap.max: 0",
            "Kernel cpu.max: 25000 100000",
            "Kernel pids.max: 8",
            "Owned container released: True",
        ),
        "podman-resources",
    ),
    (
        "04-resource-management",
        "podman_instance_budget.py",
        (
            "Single 40 MiB fill: fits the 64 MiB instance budget",
            "Two concurrent fills: refused by the shared budget",
            "Owned containers released: True",
            "Owned pod removed: True",
        ),
        "podman-rootful",
    ),
    (
        "12-snapshots",
        "podman_workspace_snapshot.py",
        (
            "Second execution reads: state from run 1",
            "New instance reads: state from run 1",
            "Owned volumes removed: True",
        ),
        "podman",
    ),
    (
        "12-snapshots",
        "podman_signed_snapshot.py",
        (
            "Signature algorithm: Ed25519",
            "Signature key ID: example-ephemeral-key",
            "Restored data: signed-state",
            "Trusted signer verified: True",
        ),
        "podman",
    ),
    (
        "12-snapshots",
        "podman_container_snapshot.py",
        (
            "Snapshot of the running workload:",
            "New instance reads: model weights v1",
            "Restored root is: read-only",
            "Owned containers and imported image removed: True",
        ),
        "podman",
    ),
    (
        "13-checkpoints",
        "podman_checkpoint.py",
        (
            "Checkpointed after the counter reached 5",
            "Restored execution continued from",
            "to 99",
            "Restored exit code: 0",
        ),
        "podman-checkpoint",
    ),
    (
        "13-checkpoints",
        "podman_workspace_checkpoint.py",
        (
            "Checkpointed and stopped after the counter reached 5",
            "Restored execution continued from",
            "to 59",
            "Workspace log lines without a gap: 60",
            "Owned containers and workspace released: True",
        ),
        "podman-checkpoint",
    ),
    (
        "04-resource-management",
        "podman_workspace_quota.py",
        (
            "Write of 8 MiB into a 4 MiB workspace: refused",
            "Bytes written before the cap: True",
            "Workspace persisted between executions: True",
            "Workspace volume and holder pod released: True",
        ),
        "podman",
    ),
    (
        "06-async-and-cancellation",
        "podman_stream_cancel.py",
        ("Termination: terminated", "Owned container released: True"),
        "podman",
    ),
    (
        "07-capabilities-and-backends",
        "podman_capabilities.py",
        (
            "Backend: podman",
            "memory_limit:",
            "cpu_limit:",
            "process_limit:",
            "share the host kernel",
        ),
        "podman",
    ),
    (
        "14-customization",
        "podman_custom_extensions.py",
        (
            "Store conformance: passed",
            "Snapshot stored in SQLite: True",
            "Restored workspace reads: kept in SQLite",
            "Snapshot deleted: True",
            "Engine clients started through the custom runner:",
        ),
        "podman",
    ),
    (
        "14-customization",
        "podman_remote_authenticator.py",
        (
            "Authenticator conformance: passed",
            "Remote output: signed:hello",
            "Termination: terminated",
            "Expired token rejected: True",
            "Forged token rejected: True",
            "Open sessions: 0",
            "Unreconciled sessions: 0",
        ),
        "podman",
    ),
    (
        "14-customization",
        "podman_policy_configuration.py",
        (
            "Provider conformance: passed",
            "Policies: loose, untrusted",
            "Untrusted plugin refused: True",
            "Selected the reachable backend: True",
            "Loose policy refused by the baseline: True",
            "Output: baseline-checked",
            "Termination: terminated",
        ),
        "podman",
    ),
    (
        "15-observability",
        "podman_event_sink.py",
        (
            "Event: sandbox.created",
            "Event: execution.finished",
            "Event: sandbox.closed",
            "Workload output in events: False",
        ),
        "podman",
    ),
    (
        "11-remote-execution",
        "podman_remote.py",
        (
            "Remote output: remote:hello",
            "Remote output: remote:again",
            "Remote exit code: 0",
            "Termination: terminated",
            "Servers used in turn: [0, 1]",
            "Unreconciled sessions: 0",
        ),
        "podman",
    ),
    (
        "15-observability",
        "podman_otel_metrics.py",
        ("Lifecycle event count: 4", "Only event-kind metric attributes: True"),
        "podman",
    ),
    (
        "15-observability",
        "podman_otel_tracing.py",
        (
            "Spans: isolattice.execution, isolattice.execution, isolattice.sandbox",
            "Execution spans nested under the sandbox span: True",
            "Timed-out execution span error type: SandboxTimeoutError",
            "Execution durations by outcome: {'failed': 1, 'finished': 1}",
            "Workload output or argv exported: False",
        ),
        "podman",
    ),
    (
        "15-observability",
        "podman_audit_log.py",
        (
            "Active instances: 1",
            "Streamed output: token=[REDACTED]",
            "Captured output: token=[REDACTED]",
            "Healthy after close: True",
            "Verified audit records: 4",
            "Token in audit log: False",
        ),
        "podman",
    ),
    (
        "16-framework-integrations",
        "podman_fastapi.py",
        (
            "FastAPI status: 200",
            "Sandbox output: fastapi-lifespan",
            "Termination: terminated",
            "Lifespan cleanup: completed",
        ),
        "podman",
    ),
    (
        "16-framework-integrations",
        "podman_starlette.py",
        (
            "Primes below 5000: 669",
            "Fibonacci(90): 2880067194370816120",
            "Unknown job: 404",
            "Lifespan cleanup: completed",
        ),
        "podman-python",
    ),
    (
        "16-framework-integrations",
        "podman_asyncio_service.py",
        (
            "Concurrent clients served: 3",
            "square 12 -> 144",
            "reverse isolattice -> ecittalosi",
            "Unknown job: refused",
            "Server closed before sandbox cleanup: True",
        ),
        "podman-python",
    ),
    (
        "16-framework-integrations",
        "podman_jupyter.py",
        (
            "Mean: 2.94",
            "Stdev: 0.336",
            "Released: True",
            "Runaway cell terminated: True",
            "Sandbox closed",
        ),
        "podman-python",
    ),
    (
        "16-framework-integrations",
        "podman_ml_training.py",
        ("Training: trained", "Model parameters: 3", "Held-out accuracy above 95%: True"),
        "podman-python",
    ),
    (
        "16-framework-integrations",
        "podman_data_processing.py",
        (
            "Input write: denied",
            "Rows processed: 6",
            "Revenue east: 82.47",
            "Revenue north: 29.99",
            "Revenue south: 22.50",
            "Host input unchanged: True",
        ),
        "podman-python",
    ),
    (
        "16-framework-integrations",
        "podman_llm_code.py",
        (
            "answer: 385",
            "steal-secret: absent",
            "exfiltrate: blocked",
            "overwrite-system: read-only",
            "infinite-loop: timed out and terminated",
        ),
        "podman-python",
    ),
    (
        "16-framework-integrations",
        "podman_background_workers.py",
        (
            "Jobs processed: 8",
            "Failed jobs: [4]",
            "Outputs: 0, 10, 20, 30, failed, 50, 60, 70",
            "Pool released after workers stopped: True",
        ),
        "podman-python",
    ),
    (
        "17-production-workflows",
        "podman_multi_tenant.py",
        (
            "acme usage: (2, 268435456)",
            "acme third instance: refused",
            "globex unaffected: True",
            "Outputs: acme-1, acme-2, globex-1",
            "acme usage after release: (0, 0)",
            "Unbounded memory claim: refused",
            "acme admitted again: acme-again",
        ),
        "podman",
    ),
    (
        "17-production-workflows",
        "podman_code_runner_service.py",
        (
            "alice: 42",
            "alice with network: refused (SandboxCapabilityError)",
            "alice without memory limit: refused (SandboxCapabilityError)",
            "mallory: refused (SandboxCapabilityError)",
            "unknown token: refused (SandboxBackendError)",
            "Open sessions after requests: 0",
            "Unreconciled sessions: 0",
        ),
        "podman",
    ),
    (
        "17-production-workflows",
        "podman_failover.py",
        (
            "Before outage: job-1 on primary",
            "Primary closed with sessions open: 0",
            "After outage: job-2 on standby",
            "Unreconciled sessions: 0",
        ),
        "podman",
    ),
    (
        "17-production-workflows",
        "podman_production_service.py",
        (
            "Debug policy refused by baseline: True",
            "Tenant instances in use: 2",
            "Shutdown signal: SIGINT",
            "Tenant instances after shutdown: 0",
            "Job outputs: ['10', 'bye', 'hello', 'token=[REDACTED]']",
            "Audit log verified: True",
            "Token in audit log: False",
        ),
        "podman",
    ),
    (
        "03-security",
        "podman_mounts_network.py",
        (
            "report input",
            "Read-only mount: write denied",
            "Output mount: written",
            "Network: default route present",
            "Host file unchanged: True",
            "Size written to host: 13",
            "Default policy routes: none",
        ),
        "podman",
    ),
    (
        "18-failure-scenarios",
        "podman_failures.py",
        (
            "Unsupported network policy: rejected",
            "Timeout cleanup: terminated",
            "Owned container released: True",
        ),
        "podman",
    ),
]


def test_every_runnable_example_has_a_live_test_case() -> None:
    root = Path(__file__).resolve().parents[2] / "examples"
    expected = {root / directory / filename for directory, filename, _, _ in EXAMPLE_CASES}
    actual = set(root.rglob("podman_*.py"))
    assert actual == expected, "every Python example must appear in the live test matrix"
    assert len(EXAMPLE_CASES) == len(expected), "duplicate example test entries"


@pytest.mark.parametrize(
    ("directory", "filename", "expected", "example_config"),
    EXAMPLE_CASES,
    indirect=["example_config"],
)
def test_runnable_examples(
    example_config: tuple[str, str, bool],
    directory: str,
    filename: str,
    expected: tuple[str, ...],
    unexpected_example_stderr: Callable[[str, bytes], list[bytes]],
) -> None:
    connection, image, allow_rootful = example_config
    root = Path(__file__).resolve().parents[2]
    script = root / "examples" / directory / filename
    executable = (
        sys.executable
        if filename
        in {
            "podman_otel_metrics.py",
            "podman_otel_tracing.py",
            "podman_fastapi.py",
            "podman_starlette.py",
            "podman_jupyter.py",
            "podman_signed_snapshot.py",
            "podman_remote.py",
            "podman_remote_authenticator.py",
            "podman_code_runner_service.py",
            "podman_failover.py",
        }
        or os.name != "nt"
        else str(Path(sys.base_prefix) / "python.exe")
    )
    environment = dict(os.environ, PYTHONPATH=str(root / "src"))
    options = ("--allow-rootful",) if allow_rootful else ()
    code, stdout, stderr = asyncio.run(
        command(
            executable,
            str(script),
            "--connection",
            connection,
            "--image",
            image,
            *options,
            environment=environment,
            timeout=120,
        )
    )
    assert code == 0, (stdout, stderr)
    if filename == "podman_jupyter.py" and sys.platform == "win32":
        # Windows kernels have no IPC transport; ipykernel always reports its localhost TCP.
        stderr = b"".join(
            line
            for line in stderr.splitlines(keepends=True)
            if b"Kernel is running over TCP without encryption" not in line
        )
    assert not unexpected_example_stderr(filename, stderr), stderr
    for text in expected:
        assert text in stdout.decode()


def _exception_tree(error: BaseException) -> list[BaseException]:
    found = [error]
    if isinstance(error, BaseExceptionGroup):
        for nested in error.exceptions:
            found.extend(_exception_tree(nested))
    for linked in (error.__cause__, error.__context__):
        if linked is not None and linked not in found:
            found.extend(_exception_tree(linked))
    return found


def test_cancel_after_real_allocation_leaves_an_unproven_container_untouched(
    podman_config: tuple[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    connection, image = podman_config

    async def check() -> None:
        original = podman._invoke
        allocated = asyncio.Event()
        gate = asyncio.Event()
        identifiers: list[str] = []

        async def invoke(
            engine: podman._Engine, operation: str, *args: str, accepted: tuple[int, ...] = (0,)
        ) -> CommandResult:
            result = await original(engine, operation, *args, accepted=accepted)
            if operation == "container creation":
                identifiers.append(result.stdout.decode().strip())
                allocated.set()
                await gate.wait()
            return result

        async def exists(identifier: str) -> bool:
            code, _, stderr = await command(
                "podman", f"--connection={connection}", "container", "exists", identifier
            )
            assert code in (0, 1), stderr
            return code == 0

        monkeypatch.setattr(podman, "_invoke", invoke)
        cancellation: BaseException | None = None
        closing: BaseException | None = None
        try:
            async with (
                Sandbox(
                    SandboxConfiguration(
                        backend=PodmanBackend(
                            PodmanBackendConfiguration(connection=connection, image=image)
                        )
                    )
                ) as sandbox,
                await sandbox.create(
                    SandboxCreateRequest(
                        policy=SandboxPolicy(execution_timeout=60, termination=fast_termination())
                    )
                ) as instance,
            ):
                handle = await instance.start(ExecutionRequest(argv=("/bin/sh", "-c", "exit 97")))
                async with asyncio.timeout(45):
                    await allocated.wait()
                cancelling = asyncio.create_task(handle.cancel(CancellationRequest(force=True)))
                try:
                    done, _ = await asyncio.wait((cancelling,), timeout=30)
                    assert done, "cancellation waited for an unnecessary allocation shield"
                finally:
                    gate.set()
                outcome = await settle(cancelling)
                cancellation = outcome.error
        except BaseException as error:
            closing = error
        try:
            # The runtime retains the uncertain allocation, so closing must also refuse.
            if closing is not None and not any(
                "original identity" in str(error) for error in _exception_tree(closing)
            ):
                raise closing
            assert cancellation is not None, "an unproven allocation was reported as released"
            assert any(
                isinstance(error, TerminationVerificationError)
                and "original identity" in str(error)
                for error in _exception_tree(cancellation)
            ), cancellation
            [identifier] = identifiers
            assert await exists(identifier), "the backend removed a container it could not prove"
        finally:
            for identifier in identifiers:
                await command("podman", f"--connection={connection}", "rm", "--force", identifier)
                assert not await exists(identifier)

    asyncio.run(check())


def test_resource_policy_matches_live_delegation(podman_config: tuple[str, str]) -> None:
    connection, image = podman_config

    async def check() -> None:
        backend = PodmanBackend(PodmanBackendConfiguration(connection=connection, image=image))
        report = await backend.discover()
        async with Sandbox(SandboxConfiguration(backend=backend)) as sandbox:
            requested = SandboxPolicy(memory_bytes=67108864, execution_timeout=60)
            if report.capabilities[Capability.MEMORY_LIMIT].state is CapabilityState.SUPPORTED:
                async with await sandbox.create(SandboxCreateRequest(policy=requested)) as instance:
                    result = await instance.run(
                        ExecutionRequest(argv=("/bin/cat", "/sys/fs/cgroup/memory.max"))
                    )
                    assert result.exit_code == 0
                    assert result.stdout == b"67108864\n"
                    assert result.termination.resources_released
            else:
                with pytest.raises(SandboxCapabilityError, match="memory"):
                    await sandbox.create(SandboxCreateRequest(policy=requested))

    asyncio.run(check())


@pytest.fixture
def mount_root(tmp_path: Path) -> Iterator[Path]:
    """A host directory the engine can read.

    Python 3.13+ on Windows gives ``mkdir(mode=0o700)`` directories, including
    pytest's ``tmp_path``, an owner-only ACL that the Podman machine cannot read.
    """
    if os.name != "nt":
        yield tmp_path
        return
    root = Path(tempfile.gettempdir()) / f"isolattice-mount-{uuid.uuid4().hex}"
    root.mkdir()
    try:
        yield root
    finally:
        shutil.rmtree(root)


def writable_directory(path: Path) -> Path:
    path.mkdir()
    # The rootless workload runs as a mapped nobody user, not as the host owner.
    path.chmod(0o777)
    return path


def test_real_bind_mounts_enforce_read_only_and_noexec(
    podman_config: tuple[str, str], mount_root: Path
) -> None:
    connection, image = podman_config
    shared = mount_root / "shared"
    shared.mkdir()
    (shared / "input.txt").write_bytes(b"host-data\n")
    script = shared / "tool.sh"
    script.write_bytes(b"#!/bin/sh\necho EXECUTED\n")
    script.chmod(0o755)
    output = writable_directory(mount_root / "output")

    async def check() -> None:
        backend = PodmanBackend(PodmanBackendConfiguration(connection=connection, image=image))
        policy = SandboxPolicy(
            mounts=(
                BindMount(str(shared), "/data"),
                BindMount(str(shared), "/tools", executable=True),
                BindMount(str(output), "/output", read_only=False),
            ),
            execution_timeout=60,
            termination=fast_termination(),
        )
        probe = (
            "cat /data/input.txt; "
            "if touch /data/new 2>/dev/null; then echo RO_WRITE_ALLOWED; "
            "else echo RO_WRITE_DENIED; fi; "
            "if /data/tool.sh 2>/dev/null; then echo EXEC_ALLOWED; else echo EXEC_DENIED; fi; "
            "/tools/tool.sh; "
            "echo sandbox-result > /output/result.txt && echo RW_WRITE_OK; "
            "ls /data"
        )
        async with (
            Sandbox(SandboxConfiguration(backend=backend)) as sandbox,
            await sandbox.create(SandboxCreateRequest(policy=policy)) as instance,
        ):
            result = await instance.run(ExecutionRequest(argv=("/bin/sh", "-c", probe)))
        assert result.exit_code == 0, result.stderr
        assert b"host-data\n" in result.stdout
        assert b"RO_WRITE_DENIED\n" in result.stdout
        assert b"EXEC_DENIED\n" in result.stdout
        assert b"EXECUTED\n" in result.stdout
        assert b"RW_WRITE_OK\n" in result.stdout
        assert result.termination.resources_released

    asyncio.run(check())
    assert (output / "result.txt").read_bytes() == b"sandbox-result\n"
    assert not (shared / "new").exists()


def test_real_missing_mount_source_fails_before_allocation(
    podman_config: tuple[str, str], tmp_path: Path
) -> None:
    connection, image = podman_config

    async def check() -> None:
        backend = PodmanBackend(PodmanBackendConfiguration(connection=connection, image=image))
        policy = SandboxPolicy(mounts=(BindMount(str(tmp_path / "missing"), "/data"),))
        async with Sandbox(SandboxConfiguration(backend=backend)) as sandbox:
            with pytest.raises(SandboxCapabilityError, match="does not exist"):
                await sandbox.create(SandboxCreateRequest(policy=policy))

    asyncio.run(check())


def test_real_devices_are_denied(podman_config: tuple[str, str]) -> None:
    connection, image = podman_config
    probe = (
        "if mknod /tmp/null c 1 3 2>/dev/null; then echo MKNOD_ALLOWED; "
        "else echo MKNOD_DENIED; fi; "
        'for node in /dev/*; do [ -b "$node" ] && echo BLOCK=$node; done; '
        "if [ -e /dev/mem ] || [ -e /dev/kmsg ]; then echo HOST_DEVICE; fi; echo DONE"
    )

    async def check() -> None:
        backend = PodmanBackend(PodmanBackendConfiguration(connection=connection, image=image))
        policy = SandboxPolicy(
            scratch_bytes=1048576, execution_timeout=60, termination=fast_termination()
        )
        async with (
            Sandbox(SandboxConfiguration(backend=backend)) as sandbox,
            await sandbox.create(SandboxCreateRequest(policy=policy)) as instance,
        ):
            result = await instance.run(ExecutionRequest(argv=("/bin/sh", "-c", probe)))
        assert result.exit_code == 0, result.stderr
        assert b"MKNOD_DENIED\n" in result.stdout
        assert b"BLOCK=" not in result.stdout
        assert b"HOST_DEVICE" not in result.stdout
        assert b"DONE\n" in result.stdout

    asyncio.run(check())


def test_real_usage_reads_the_container_cgroup(podman_config: tuple[str, str]) -> None:
    connection, image = podman_config
    # 32 MiB in the tmpfs is charged to the container's memory cgroup.
    probe = (
        "dd if=/dev/zero of=/tmp/fill bs=1048576 count=32 2>/dev/null; "
        "end=$(($(date +%s) + 2)); while [ $(date +%s) -lt $end ]; do :; done; "
        "sleep 60 & echo ready; sleep 60; echo done"
    )

    async def check() -> None:
        backend = PodmanBackend(PodmanBackendConfiguration(connection=connection, image=image))
        policy = SandboxPolicy(
            scratch_bytes=64 * 1048576, execution_timeout=120, termination=fast_termination()
        )
        async with (
            Sandbox(SandboxConfiguration(backend=backend)) as sandbox,
            await sandbox.create(SandboxCreateRequest(policy=policy)) as instance,
        ):
            handle = await instance.start(ExecutionRequest(argv=("/bin/sh", "-c", probe)))
            async for chunk in handle.output():
                if b"ready" in chunk.data:
                    break
            first = await handle.usage()
            await asyncio.sleep(0.5)
            second = await handle.usage()
            report = await handle.cancel(CancellationRequest())
        assert first.memory_bytes is not None
        assert first.memory_bytes >= 32 * 1048576
        assert first.processes is not None
        assert first.processes >= 3
        assert first.cpu_seconds is not None
        assert first.cpu_seconds >= 0.5
        assert second.cpu_seconds is not None
        assert second.cpu_seconds >= first.cpu_seconds
        assert report is not None
        assert report.resources_released

    asyncio.run(check())


def test_real_enabled_network_has_egress_and_no_published_ports(
    podman_config: tuple[str, str],
) -> None:
    connection, image = podman_config

    async def check() -> None:
        backend = PodmanBackend(PodmanBackendConfiguration(connection=connection, image=image))
        policy = SandboxPolicy(
            network=NetworkAccess.ENABLED,
            execution_timeout=60,
            termination=fast_termination(),
        )
        async with Sandbox(SandboxConfiguration(backend=backend)) as sandbox:
            async with await sandbox.create(SandboxCreateRequest(policy=policy)) as instance:
                result = await instance.run(
                    ExecutionRequest(argv=("/bin/sh", "-c", "/sbin/ip route; /sbin/ip -o link"))
                )
            assert result.exit_code == 0, result.stderr
            assert b"default" in result.stdout
            links = [line for line in result.stdout.splitlines() if b": lo:" not in line]
            assert any(b"link/ether" in line for line in links)
            async with await sandbox.create(
                SandboxCreateRequest(policy=SandboxPolicy())
            ) as instance:
                isolated = await instance.run(ExecutionRequest(argv=("/sbin/ip", "route")))
            assert isolated.stdout == b""

    asyncio.run(check())


def test_real_combined_policy(podman_config: tuple[str, str], mount_root: Path) -> None:
    connection, image = podman_config
    shared = mount_root / "shared"
    shared.mkdir()
    (shared / "input.txt").write_bytes(b"combined\n")
    output = writable_directory(mount_root / "output")

    async def check() -> None:
        backend = PodmanBackend(PodmanBackendConfiguration(connection=connection, image=image))
        report = await backend.discover()
        limited = report.capabilities[Capability.MEMORY_LIMIT].state is CapabilityState.SUPPORTED
        policy = SandboxPolicy(
            network=NetworkAccess.ENABLED,
            mounts=(
                BindMount(str(shared), "/data"),
                BindMount(str(output), "/output", read_only=False),
            ),
            memory_bytes=67108864 if limited else None,
            scratch_bytes=1048576,
            execution_timeout=60,
            termination=fast_termination(),
        )
        probe = (
            "cp /data/input.txt /output/copy.txt; "
            "head -c 2097152 /dev/zero > /tmp/fill 2>/dev/null && echo SCRATCH_UNBOUNDED; "
            "touch / 2>/dev/null || echo ROOT_READ_ONLY; id -u; "
            "/sbin/ip route | grep -q default && echo NETWORK; "
            "cat /sys/fs/cgroup/memory.max 2>/dev/null || true"
        )
        async with (
            Sandbox(SandboxConfiguration(backend=backend)) as sandbox,
            await sandbox.create(SandboxCreateRequest(policy=policy)) as instance,
        ):
            result = await instance.run(ExecutionRequest(argv=("/bin/sh", "-c", probe)))
        assert b"SCRATCH_UNBOUNDED" not in result.stdout
        assert b"ROOT_READ_ONLY\n" in result.stdout
        assert b"65534\n" in result.stdout
        assert b"NETWORK\n" in result.stdout
        if limited:
            assert b"67108864\n" in result.stdout
        assert result.termination.resources_released

    asyncio.run(check())
    assert (output / "copy.txt").read_bytes() == b"combined\n"
