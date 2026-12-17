"""Checkpoint a workload that writes to its workspace and resume it in the same instance.

Workspace volumes are not part of a CRIU archive, so a workspace checkpoint
restores only into the instance that took it, where the volume still holds the
files the workload wrote. Rootful Podman with CRIU is required.
"""

import argparse
import asyncio
import tempfile

from isolattice import (
    CancellationRequest,
    Capability,
    CheckpointRequest,
    CheckpointRestoreRequest,
    ExecutionRequest,
    LocalArtifactStore,
    LocalArtifactStoreConfiguration,
    PodmanBackend,
    PodmanBackendConfiguration,
    Sandbox,
    SandboxConfiguration,
    SandboxCreateRequest,
    SandboxPolicy,
)

LAST = 59
COUNTER = ExecutionRequest(
    argv=(
        "/bin/sh",
        "-c",
        f"i=0; while [ $i -le {LAST} ]; do echo $i; echo line$i >> /workspace/log; "
        "i=$((i+1)); sleep 0.1; done",
    )
)


async def main(connection: str, image: str, allow_rootful: bool = False) -> None:
    backend = PodmanBackend(
        PodmanBackendConfiguration(connection=connection, image=image, allow_rootful=allow_rootful)
    )
    policy = SandboxPolicy(
        workspace=True,
        execution_timeout=120,
        required_capabilities=(Capability.WORKSPACE, Capability.CHECKPOINTS),
    )
    with tempfile.TemporaryDirectory() as directory:
        store = LocalArtifactStore(LocalArtifactStoreConfiguration(directory))
        async with (
            Sandbox(SandboxConfiguration(backend=backend, artifact_store=store)) as sandbox,
            await sandbox.create(SandboxCreateRequest(policy=policy)) as instance,
        ):
            handle = await instance.start(COUNTER)
            stream = handle.output()
            seen = b""
            async for chunk in stream:
                seen += chunk.data
                if b"\n5\n" in seen:
                    break
            await handle.checkpoint(CheckpointRequest("workspace.ckpt", leave_running=False))
            async for _ in stream:
                pass
            report = await handle.cancel(CancellationRequest())
            if report is None or not report.resources_released:
                raise RuntimeError("the checkpointed execution was not released")
            print("Checkpointed and stopped after the counter reached 5")
            resumed = await instance.restore(CheckpointRestoreRequest("workspace.ckpt"))
            async for _ in resumed.output():
                pass
            result = await resumed.wait()
            numbers = [int(value) for value in result.stdout.split()]
            if not numbers or numbers != list(range(numbers[0], LAST + 1)) or numbers[0] < 6:
                raise RuntimeError("the restored counter did not continue from its checkpoint")
            print(f"Restored execution continued from {numbers[0]} to {numbers[-1]}")
            log = await instance.run(ExecutionRequest(argv=("/bin/cat", "/workspace/log")))
            lines = log.stdout.decode().split()
            if lines != [f"line{index}" for index in range(LAST + 1)]:
                raise RuntimeError("the workspace log has a gap or duplicate")
            print(f"Workspace log lines without a gap: {len(lines)}")
    print("Owned containers and workspace released: True")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--connection", required=True, help="Explicit rootful connection")
    parser.add_argument("--image", required=True, help="Local image containing /bin/sh")
    parser.add_argument(
        "--allow-rootful", action="store_true", help="Explicit privileged-engine opt-in"
    )
    arguments = parser.parse_args()
    asyncio.run(main(arguments.connection, arguments.image, arguments.allow_rootful))
