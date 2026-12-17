"""Live Podman instance features: scratch caps, workspaces, snapshots, pod budgets, CRIU.

Every assertion observes real kernel or engine behavior. Rootful tests touch only
resources labeled and named for the sandbox they create.
"""

import asyncio
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from isolattice import (
    ArtifactExistenceRequest,
    ArtifactPublication,
    CancellationRequest,
    Capability,
    CapabilityState,
    CheckpointRequest,
    CheckpointRestoreRequest,
    ExecutionHandle,
    ExecutionRequest,
    LocalArtifactStore,
    LocalArtifactStoreConfiguration,
    PodmanBackend,
    PodmanBackendConfiguration,
    ResourceBudget,
    Sandbox,
    SandboxBackendError,
    SandboxCapabilityError,
    SandboxConfiguration,
    SandboxCreateRequest,
    SandboxPolicy,
    SnapshotRequest,
    TerminationPolicy,
)

pytestmark = pytest.mark.podman

_TERMINATION = TerminationPolicy(verification_interval=0.1)


async def _drain_and_wait(handle: ExecutionHandle) -> None:
    async for _ in handle.output():
        pass
    await handle.wait()


def _owned_leftovers(connection: str, sandbox_id: str) -> list[str]:
    executable = shutil.which("podman")
    assert executable is not None
    found: list[str] = []
    queries: list[tuple[str, ...]] = [
        ("ps", "-a", "--filter", f"label=io.isolattice.sandbox={sandbox_id}"),
        ("ps", "-a", "--filter", f"name={sandbox_id}"),
        ("pod", "ps", "--filter", f"label=io.isolattice.sandbox={sandbox_id}"),
        ("pod", "ps", "--filter", f"name={sandbox_id}"),
        ("volume", "ls", "--filter", f"label=io.isolattice.sandbox={sandbox_id}"),
    ]
    for query in queries:
        output = subprocess.run(
            [executable, f"--connection={connection}", *query, "-q"],
            check=True,
            capture_output=True,
            timeout=60,
        ).stdout
        found.extend(f"{query[0]}:{line}" for line in output.decode().split())
    return found


def test_scratch_tmpfs_is_size_capped(podman_config: tuple[str, str]) -> None:
    connection, image = podman_config

    async def check() -> None:
        configured = PodmanBackend(PodmanBackendConfiguration(connection=connection, image=image))
        report = await configured.discover()
        assert report.capabilities[Capability.DISK_LIMIT].state is CapabilityState.SUPPORTED
        policy = SandboxPolicy(
            scratch_bytes=1048576,
            required_capabilities=(Capability.DISK_LIMIT,),
            termination=_TERMINATION,
        )
        async with (
            Sandbox(SandboxConfiguration(backend=configured)) as sandbox,
            await sandbox.create(SandboxCreateRequest(policy=policy)) as instance,
        ):
            sandbox_id = instance.sandbox_id
            result = await instance.run(
                ExecutionRequest(
                    argv=(
                        "/bin/sh",
                        "-c",
                        "dd if=/dev/zero of=/tmp/fill bs=1024 count=2048 2>/dev/null; "
                        "echo rc=$?; wc -c < /tmp/fill; "
                        "touch /root-write 2>/dev/null; echo root=$?",
                    )
                )
            )
            assert result.exit_code == 0, result.stderr
            lines = result.stdout.decode().split()
            assert lines[0] != "rc=0"
            assert int(lines[1]) <= 1048576
            assert lines[2] != "root=0"
        assert _owned_leftovers(connection, sandbox_id) == []

    asyncio.run(check())


def test_workspace_persists_and_snapshot_restores(
    podman_config: tuple[str, str], tmp_path: Path
) -> None:
    connection, image = podman_config
    policy = SandboxPolicy(
        workspace=True,
        required_capabilities=(Capability.WORKSPACE, Capability.SNAPSHOTS),
        termination=_TERMINATION,
    )

    async def check() -> None:
        key = "workspace.tar"
        store = LocalArtifactStore(LocalArtifactStoreConfiguration(tmp_path))
        configured = PodmanBackend(PodmanBackendConfiguration(connection=connection, image=image))
        async with Sandbox(
            SandboxConfiguration(backend=configured, artifact_store=store)
        ) as sandbox:
            async with await sandbox.create(SandboxCreateRequest(policy=policy)) as first:
                first_id = first.sandbox_id
                assert first.workspace_path == "/workspace"
                written = await first.run(
                    ExecutionRequest(
                        argv=(
                            "/bin/sh",
                            "-c",
                            "mkdir -p nested && printf persisted > nested/data.txt && "
                            "ln -s nested/data.txt link",
                        ),
                        cwd="/workspace",
                    )
                )
                assert written.exit_code == 0, written.stderr
                read = await first.run(
                    ExecutionRequest(argv=("/bin/cat", "/workspace/link"), cwd="/workspace")
                )
                assert read.stdout == b"persisted"
                manifest = await first.snapshot(SnapshotRequest(key))
                assert manifest.backend == "podman"
                assert await store.exists(ArtifactExistenceRequest(key))
            assert _owned_leftovers(connection, first_id) == []
            async with await sandbox.create(
                SandboxCreateRequest(policy=policy, workspace_snapshot=key)
            ) as second:
                second_id = second.sandbox_id
                restored = await second.run(
                    ExecutionRequest(
                        argv=(
                            "/bin/sh",
                            "-c",
                            "cat /workspace/nested/data.txt; printf more >> /workspace/new.txt",
                        )
                    )
                )
                assert restored.exit_code == 0, restored.stderr
                assert restored.stdout == b"persisted"
            assert _owned_leftovers(connection, second_id) == []

    asyncio.run(check())


def test_rootless_instance_budget_is_rejected(
    podman_resources_config: tuple[str, str, bool],
) -> None:
    connection, image, rootful = podman_resources_config
    if rootful:
        pytest.skip("the resource connection is rootful")

    async def check() -> None:
        configured = PodmanBackend(PodmanBackendConfiguration(connection=connection, image=image))
        report = await configured.discover()
        evidence = report.capabilities[Capability.INSTANCE_LIMITS]
        assert evidence.state is CapabilityState.UNSUPPORTED
        assert "rootless" in evidence.detail
        async with Sandbox(SandboxConfiguration(backend=configured)) as sandbox:
            with pytest.raises(SandboxCapabilityError, match="rootful"):
                await sandbox.create(
                    SandboxCreateRequest(
                        policy=SandboxPolicy(
                            instance_budget=ResourceBudget(memory_bytes=67108864),
                        )
                    )
                )

    asyncio.run(check())


def test_rootless_checkpoints_are_rejected(podman_config: tuple[str, str]) -> None:
    connection, image = podman_config

    async def check() -> None:
        configured = PodmanBackend(PodmanBackendConfiguration(connection=connection, image=image))
        report = await configured.discover()
        assert report.capabilities[Capability.CHECKPOINTS].state is CapabilityState.UNSUPPORTED
        async with Sandbox(SandboxConfiguration(backend=configured)) as sandbox:
            with pytest.raises(SandboxCapabilityError, match="rootful"):
                await sandbox.create(
                    SandboxCreateRequest(
                        policy=SandboxPolicy(
                            required_capabilities=(Capability.CHECKPOINTS,),
                        )
                    )
                )

    asyncio.run(check())


def test_rootful_pod_budget_is_shared_by_executions(
    podman_rootful_config: tuple[str, str],
) -> None:
    connection, image = podman_rootful_config

    async def check() -> None:
        configured = PodmanBackend(
            PodmanBackendConfiguration(connection=connection, image=image, allow_rootful=True)
        )
        report = await configured.discover()
        assert report.capabilities[Capability.INSTANCE_LIMITS].state is CapabilityState.SUPPORTED
        policy = SandboxPolicy(
            instance_budget=ResourceBudget(memory_bytes=67108864, cpu_cores=0.5),
            scratch_bytes=50331648,
            required_capabilities=(Capability.INSTANCE_LIMITS,),
            execution_timeout=60,
            termination=_TERMINATION,
        )
        # Each execution alone fits the 64 MiB pod budget; together they exceed it.
        fill = ExecutionRequest(
            argv=(
                "/bin/sh",
                "-c",
                "dd if=/dev/zero of=/tmp/fill bs=1048576 count=40 2>/dev/null || exit 3; sleep 4",
            )
        )
        async with (
            Sandbox(SandboxConfiguration(backend=configured)) as sandbox,
            await sandbox.create(SandboxCreateRequest(policy=policy)) as instance,
        ):
            sandbox_id = instance.sandbox_id
            alone = await instance.run(fill)
            assert alone.exit_code == 0, alone.stderr
            first = await instance.start(fill)
            second = await instance.start(fill)
            results = await asyncio.gather(first.wait(), second.wait())
            codes = sorted(result.exit_code for result in results)
            # The shared cgroup refuses the combined fill (tmpfs ENOMEM) or OOM-kills.
            assert codes != [0, 0], codes
            assert set(codes) <= {0, 3, 137}, codes
            assert all(result.termination.resources_released for result in results)
        assert _owned_leftovers(connection, sandbox_id) == []

    asyncio.run(check())


def test_rootful_checkpoint_restores_into_new_instance(
    podman_checkpoint_config: tuple[str, str], tmp_path: Path
) -> None:
    connection, image = podman_checkpoint_config
    policy = SandboxPolicy(
        required_capabilities=(Capability.CHECKPOINTS,),
        execution_timeout=120,
        termination=_TERMINATION,
    )
    counter = ExecutionRequest(
        argv=(
            "/bin/sh",
            "-c",
            "i=0; while [ $i -lt 40 ]; do echo n$i; echo e$i >&2; i=$((i+1)); sleep 0.2; done; "
            "exit 7",
        )
    )

    async def check() -> None:
        key = "execution.ckpt"
        configured = PodmanBackend(
            PodmanBackendConfiguration(connection=connection, image=image, allow_rootful=True)
        )
        report = await configured.discover()
        assert report.capabilities[Capability.CHECKPOINTS].state is CapabilityState.LIMITED
        store = LocalArtifactStore(LocalArtifactStoreConfiguration(tmp_path))
        async with Sandbox(
            SandboxConfiguration(backend=configured, artifact_store=store)
        ) as sandbox:
            async with await sandbox.create(SandboxCreateRequest(policy=policy)) as source:
                source_id = source.sandbox_id
                handle = await source.start(counter)
                stream = handle.output()
                seen = b""
                async for chunk in stream:
                    if chunk.stream == "stdout":
                        seen += chunk.data
                    if b"n5\n" in seen:
                        break
                manifest = await handle.checkpoint(CheckpointRequest(key))
                assert manifest.backend == "podman"
                async for _ in stream:
                    pass
                original = await handle.wait()
                assert original.exit_code == 7
                assert original.stdout.decode().split() == [f"n{index}" for index in range(40)]
            assert _owned_leftovers(connection, source_id) == []
            async with await sandbox.create(SandboxCreateRequest(policy=policy)) as target:
                target_id = target.sandbox_id
                resumed = await target.restore(CheckpointRestoreRequest(key))
                async for _ in resumed.output():
                    pass
                restored = await resumed.wait()
            assert _owned_leftovers(connection, target_id) == []
        assert restored.exit_code == 7, restored.stderr
        lines = restored.stdout.decode().split()
        errors = restored.stderr.decode().split()
        first = int(lines[0][1:])
        assert first >= 6
        assert lines == [f"n{index}" for index in range(first, 40)]
        assert errors[-1] == "e39"
        assert len(errors) <= len(lines) + 1

    asyncio.run(check())


_COUNTER_AND_FILE = r"""
( i=0; while [ $i -lt 40 ]; do echo t$i >&3; i=$((i+1)); sleep 0.2; done ) & writer=$!
i=0; while [ $i -lt 40 ]; do echo n$i; i=$((i+1)); sleep 0.2; done
"""

# crun: an established loopback connection is dumped and closed on restore.
_TREE_ESTABLISHED = (
    r"""
exec 3>>/tmp/tree.log
nc -l -p 7000 > /tmp/recv.txt & listener=$!
sleep 0.5
( i=0; while [ $i -lt 40 ]; do echo s$i; i=$((i+1)); sleep 0.2; done; sleep 1 ) \
  | nc 127.0.0.1 7000 &
sender=$!
"""
    + _COUNTER_AND_FILE
    + r"""
wait $writer; wait $sender; sleep 0.3; kill $listener 2>/dev/null
echo recv=$(tr '\n' , < /tmp/recv.txt)
echo file=$(tr '\n' , < /tmp/tree.log)
"""
)

# Other runtimes: only a listening socket, which the dump accepts without --tcp-established.
_TREE_LISTENING = (
    r"""
exec 3>>/tmp/tree.log
nc -l -p 7000 > /tmp/recv.txt & listener=$!
"""
    + _COUNTER_AND_FILE
    + r"""
wait $writer
echo late | timeout 5 nc 127.0.0.1 7000; echo client=$?; sleep 0.3; kill $listener 2>/dev/null
echo recv=$(tr '\n' , < /tmp/recv.txt)
echo file=$(tr '\n' , < /tmp/tree.log)
"""
)

_HOLDS_TCP = (
    "nc -l -p 7000 >/dev/null & sleep 0.5; "
    "( sleep 60 ) | nc 127.0.0.1 7000 & sleep 0.5; echo ready; sleep 60"
)


def _oci_runtime(connection: str) -> str:
    executable = shutil.which("podman")
    assert executable is not None
    return (
        subprocess.run(
            [
                executable,
                f"--connection={connection}",
                "info",
                "--format",
                "{{.Host.OCIRuntime.Name}}",
            ],
            check=True,
            capture_output=True,
            timeout=60,
        )
        .stdout.decode()
        .strip()
        .rsplit("/", 1)[-1]
    )


def test_rootful_checkpoint_moves_a_process_tree_with_files_and_sockets(
    podman_checkpoint_config: tuple[str, str], tmp_path: Path
) -> None:
    connection, image = podman_checkpoint_config
    established = _oci_runtime(connection) == "crun"
    policy = SandboxPolicy(
        scratch_bytes=8 * 2**20,
        required_capabilities=(Capability.CHECKPOINTS,),
        execution_timeout=120,
        termination=_TERMINATION,
    )

    async def check() -> None:
        configured = PodmanBackend(
            PodmanBackendConfiguration(connection=connection, image=image, allow_rootful=True)
        )
        async with Sandbox(
            SandboxConfiguration(
                backend=configured,
                artifact_store=LocalArtifactStore(LocalArtifactStoreConfiguration(tmp_path)),
            )
        ) as sandbox:
            if not established:
                # Without --tcp-close the dump refuses established TCP and the workload runs on.
                async with await sandbox.create(SandboxCreateRequest(policy=policy)) as holder:
                    holder_id = holder.sandbox_id
                    handle = await holder.start(
                        ExecutionRequest(argv=("/bin/sh", "-c", _HOLDS_TCP))
                    )
                    stream = handle.output()
                    async for chunk in stream:
                        if b"ready" in chunk.data:
                            break
                    with pytest.raises(SandboxBackendError):
                        await handle.checkpoint(CheckpointRequest("refused.ckpt"))
                    report = await handle.cancel(CancellationRequest())
                    assert report is not None
                    assert report.resources_released
                assert _owned_leftovers(connection, holder_id) == []
            tree = _TREE_ESTABLISHED if established else _TREE_LISTENING
            async with await sandbox.create(SandboxCreateRequest(policy=policy)) as source:
                source_id = source.sandbox_id
                handle = await source.start(ExecutionRequest(argv=("/bin/sh", "-c", tree)))
                stream = handle.output()
                seen = b""
                async for chunk in stream:
                    seen += chunk.data
                    if b"n5\n" in seen:
                        break
                await handle.checkpoint(CheckpointRequest("tree.ckpt", leave_running=False))
                async for _ in stream:
                    pass
                # A moved execution ends as cancelled; its stop is still verified.
                with pytest.raises(asyncio.CancelledError):
                    await handle.wait()
                report = await handle.cancel(CancellationRequest())
                assert report is not None
                assert report.resources_released
            assert _owned_leftovers(connection, source_id) == []
            async with await sandbox.create(SandboxCreateRequest(policy=policy)) as target:
                target_id = target.sandbox_id
                resumed = await target.restore(CheckpointRestoreRequest("tree.ckpt"))
                async for _ in resumed.output():
                    pass
                restored = await resumed.wait()
            assert _owned_leftovers(connection, target_id) == []
        assert restored.exit_code == 0, restored.stderr
        lines = restored.stdout.decode().split()
        counted = [line for line in lines if line.startswith("n")]
        assert int(counted[0][1:]) >= 6
        assert counted == [f"n{index}" for index in range(int(counted[0][1:]), 40)]
        values = dict(line.split("=", 1) for line in lines if "=" in line)
        # The background writer kept its inherited descriptor and tmpfs file: no gap.
        assert values["file"].rstrip(",").split(",") == [f"t{index}" for index in range(40)]
        received = values["recv"].rstrip(",").split(",")
        if established:
            # Established loopback TCP is dumped but closed on restore; nothing after the move.
            assert received == [f"s{index}" for index in range(len(received))]
            assert len(received) < 40
        else:
            # runc restores the listening socket but leaves loopback down under
            # --network none, so even a local connection after the move fails.
            assert values["client"] != "0"
            assert received == [""]

    asyncio.run(check())


def test_restore_rejects_foreign_archive(
    podman_checkpoint_config: tuple[str, str], tmp_path: Path
) -> None:
    connection, image = podman_checkpoint_config
    archive = tmp_path / "foreign.tar.gz"
    executable = shutil.which("podman")
    assert executable is not None
    name = f"isolattice-foreign-{os.getpid()}"
    command = [executable, f"--connection={connection}"]
    # A container without the hardened shape (default capabilities, root user).
    subprocess.run(
        [
            *command,
            "run",
            "-d",
            "--name",
            name,
            "--label",
            "io.isolattice.sandbox=foreign-test",
            "--log-driver",
            "k8s-file",
            image,
            "sleep",
            "60",
        ],
        check=True,
        capture_output=True,
        timeout=120,
    )
    try:
        checkpointed = subprocess.run(
            [*command, "container", "checkpoint", "--export", str(archive), name],
            check=False,
            capture_output=True,
            timeout=120,
        )
        # The disposable foreign container holds no workload data, so show the engine error.
        assert checkpointed.returncode == 0, checkpointed.stderr.decode(errors="replace")
    finally:
        subprocess.run(
            [*command, "rm", "-f", "-t", "0", name], check=True, capture_output=True, timeout=60
        )

    async def check() -> None:
        from isolattice import SandboxArtifactError
        from isolattice._artifacts import seal
        from isolattice.models import ArtifactKind

        key = "foreign.ckpt"
        manifest = await seal(
            ArtifactKind.EXECUTION_CHECKPOINT, "podman", "backend-checkpoint", archive, key
        )
        store_root = tmp_path / "store"
        store_root.mkdir()
        store = LocalArtifactStore(LocalArtifactStoreConfiguration(store_root))
        await store.publish(ArtifactPublication(key, archive, manifest))
        configured = PodmanBackend(
            PodmanBackendConfiguration(connection=connection, image=image, allow_rootful=True)
        )
        async with Sandbox(
            SandboxConfiguration(backend=configured, artifact_store=store)
        ) as sandbox:
            async with await sandbox.create(
                SandboxCreateRequest(
                    policy=SandboxPolicy(
                        required_capabilities=(Capability.CHECKPOINTS,),
                        termination=_TERMINATION,
                    )
                )
            ) as target:
                target_id = target.sandbox_id
                handle = await target.restore(CheckpointRestoreRequest(key))
                with pytest.raises(SandboxArtifactError, match="unprivileged user"):
                    await _drain_and_wait(handle)
            assert _owned_leftovers(connection, target_id) == []

    asyncio.run(check())


def test_capped_workspace_is_enforced_persisted_and_snapshotted(
    podman_config: tuple[str, str], tmp_path: Path
) -> None:
    connection, image = podman_config
    cap = 4 * 2**20
    policy = SandboxPolicy(
        workspace=True,
        workspace_bytes=cap,
        required_capabilities=(Capability.WORKSPACE, Capability.DISK_LIMIT, Capability.SNAPSHOTS),
        termination=_TERMINATION,
    )
    fill = ExecutionRequest(
        argv=(
            "/bin/sh",
            "-c",
            "printf kept > /workspace/kept.txt; "
            "dd if=/dev/zero of=/workspace/fill bs=1024 count=8192 2>/dev/null; echo rc=$?; "
            "wc -c < /workspace/fill; rm /workspace/fill",
        )
    )

    async def check() -> None:
        store = LocalArtifactStore(LocalArtifactStoreConfiguration(tmp_path))
        configured = PodmanBackend(PodmanBackendConfiguration(connection=connection, image=image))
        async with Sandbox(
            SandboxConfiguration(backend=configured, artifact_store=store)
        ) as sandbox:
            async with await sandbox.create(SandboxCreateRequest(policy=policy)) as first:
                first_id = first.sandbox_id
                filled = await first.run(fill)
                assert filled.exit_code == 0, filled.stderr
                rc, size = filled.stdout.decode().split()
                assert rc != "rc=0"
                assert int(size) <= cap
                # The holder pod keeps the tmpfs mounted between executions.
                kept = await first.run(ExecutionRequest(argv=("/bin/cat", "/workspace/kept.txt")))
                assert kept.stdout == b"kept"
                await first.snapshot(SnapshotRequest("capped.tar"))
            assert _owned_leftovers(connection, first_id) == []
            async with await sandbox.create(
                SandboxCreateRequest(policy=policy, workspace_snapshot="capped.tar")
            ) as second:
                second_id = second.sandbox_id
                restored = await second.run(fill)
                assert restored.exit_code == 0, restored.stderr
                assert restored.stdout.decode().split()[0] != "rc=0"
                kept = await second.run(ExecutionRequest(argv=("/bin/cat", "/workspace/kept.txt")))
                assert kept.stdout == b"kept"
            assert _owned_leftovers(connection, second_id) == []

    asyncio.run(check())


_CONNECTED = r"""
nc -l -p 7000 > /tmp/recv.txt & listener=$!
sleep 0.5
( i=0; while [ $i -lt 40 ]; do echo s$i; i=$((i+1)); sleep 0.2; done ) | nc 127.0.0.1 7000 &
sender=$!
i=0; while [ $i -lt 40 ]; do echo n$i; i=$((i+1)); sleep 0.2; done
wait $sender; sleep 0.5; kill $listener 2>/dev/null
echo recv=$(tr '\n' , < /tmp/recv.txt)
"""

_COUNTER = "i=0; while [ $i -lt 40 ]; do echo n$i; i=$((i+1)); sleep 0.2; done"


def test_restore_can_keep_established_connections(
    podman_checkpoint_config: tuple[str, str], tmp_path: Path
) -> None:
    connection, image = podman_checkpoint_config
    crun = _oci_runtime(connection) == "crun"
    policy = SandboxPolicy(
        scratch_bytes=8 * 2**20,
        required_capabilities=(Capability.CHECKPOINTS,),
        execution_timeout=120,
        termination=_TERMINATION,
    )

    async def check() -> None:
        configured = PodmanBackend(
            PodmanBackendConfiguration(connection=connection, image=image, allow_rootful=True)
        )
        async with Sandbox(
            SandboxConfiguration(
                backend=configured,
                artifact_store=LocalArtifactStore(LocalArtifactStoreConfiguration(tmp_path)),
            )
        ) as sandbox:
            async with await sandbox.create(SandboxCreateRequest(policy=policy)) as source:
                source_id = source.sandbox_id
                # runc cannot dump established TCP, so it moves a plain counter instead.
                workload = _CONNECTED if crun else _COUNTER
                handle = await source.start(ExecutionRequest(argv=("/bin/sh", "-c", workload)))
                stream = handle.output()
                seen = b""
                async for chunk in stream:
                    seen += chunk.data
                    if b"n5\n" in seen:
                        break
                await handle.checkpoint(CheckpointRequest("kept.ckpt", leave_running=False))
                async for _ in stream:
                    pass
                with pytest.raises(asyncio.CancelledError):
                    await handle.wait()
                report = await handle.cancel(CancellationRequest())
                assert report is not None
                assert report.resources_released
            assert _owned_leftovers(connection, source_id) == []
            async with await sandbox.create(SandboxCreateRequest(policy=policy)) as target:
                target_id = target.sandbox_id
                if not crun:
                    with pytest.raises(SandboxCapabilityError, match="crun"):
                        await _drain_and_wait(
                            await target.restore(
                                CheckpointRestoreRequest("kept.ckpt", keep_connections=True)
                            )
                        )
                    restored = None
                else:
                    resumed = await target.restore(
                        CheckpointRestoreRequest("kept.ckpt", keep_connections=True)
                    )
                    async for _ in resumed.output():
                        pass
                    restored = await resumed.wait()
            assert _owned_leftovers(connection, target_id) == []
            # The restored container keeps the original name and labels until it is removed.
            assert _owned_leftovers(connection, source_id) == []
        if restored is None:
            return
        assert restored.exit_code == 0, restored.stderr
        lines = restored.stdout.decode().split()
        counted = [line for line in lines if line.startswith("n")]
        assert counted == [f"n{index}" for index in range(int(counted[0][1:]), 40)]
        values = dict(line.split("=", 1) for line in lines if "=" in line)
        # The connection survived the move: every message arrived, with no gap.
        assert values["recv"].rstrip(",").split(",") == [f"s{index}" for index in range(40)]

    asyncio.run(check())


def test_workspace_checkpoint_restores_only_into_its_instance(
    podman_checkpoint_config: tuple[str, str], tmp_path: Path
) -> None:
    connection, image = podman_checkpoint_config
    policy = SandboxPolicy(
        workspace=True,
        required_capabilities=(Capability.WORKSPACE, Capability.CHECKPOINTS),
        execution_timeout=120,
        termination=_TERMINATION,
    )
    counter = ExecutionRequest(
        argv=(
            "/bin/sh",
            "-c",
            "i=0; while [ $i -lt 30 ]; do echo n$i; echo w$i >> /workspace/log; "
            "i=$((i+1)); sleep 0.2; done",
        )
    )

    async def check() -> None:
        from isolattice import SandboxArtifactError

        configured = PodmanBackend(
            PodmanBackendConfiguration(connection=connection, image=image, allow_rootful=True)
        )
        async with Sandbox(
            SandboxConfiguration(
                backend=configured,
                artifact_store=LocalArtifactStore(LocalArtifactStoreConfiguration(tmp_path)),
            )
        ) as sandbox:
            async with await sandbox.create(SandboxCreateRequest(policy=policy)) as instance:
                instance_id = instance.sandbox_id
                handle = await instance.start(counter)
                stream = handle.output()
                seen = b""
                async for chunk in stream:
                    seen += chunk.data
                    if b"n5\n" in seen:
                        break
                await handle.checkpoint(CheckpointRequest("workspace.ckpt", leave_running=False))
                async for _ in stream:
                    pass
                with pytest.raises(asyncio.CancelledError):
                    await handle.wait()
                await handle.cancel(CancellationRequest())
                resumed = await instance.restore(CheckpointRestoreRequest("workspace.ckpt"))
                async for _ in resumed.output():
                    pass
                restored = await resumed.wait()
                assert restored.exit_code == 0, restored.stderr
                lines = restored.stdout.decode().split()
                assert lines == [f"n{index}" for index in range(int(lines[0][1:]), 30)]
                log = await instance.run(ExecutionRequest(argv=("/bin/cat", "/workspace/log")))
                assert log.stdout.decode().split() == [f"w{index}" for index in range(30)]
            assert _owned_leftovers(connection, instance_id) == []
            async with await sandbox.create(SandboxCreateRequest(policy=policy)) as other:
                other_id = other.sandbox_id
                with pytest.raises(SandboxArtifactError, match="this instance"):
                    await _drain_and_wait(
                        await other.restore(CheckpointRestoreRequest("workspace.ckpt"))
                    )
            assert _owned_leftovers(connection, other_id) == []

    asyncio.run(check())
