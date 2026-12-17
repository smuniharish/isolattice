"""Persist a Docker workspace, snapshot it and a running root, and restore both."""

import argparse
import asyncio
import tempfile

from isolattice import (
    CancellationRequest,
    Capability,
    ContainerSnapshotRequest,
    DockerBackend,
    DockerBackendConfiguration,
    ExecutionRequest,
    LocalArtifactStore,
    LocalArtifactStoreConfiguration,
    Sandbox,
    SandboxConfiguration,
    SandboxCreateRequest,
    SandboxPolicy,
    SnapshotRequest,
)

# The workload writes into its writable container layer, then waits to be snapshotted.
_WRITER = (
    "mkdir -p /var/tmp/app && echo 'model weights v1' > /var/tmp/app/state.txt && "
    "echo ready && sleep 60"
)


async def main(
    host: str, image: str, executable: str | None = None, allow_rootful: bool = False
) -> None:
    backend = DockerBackend(
        DockerBackendConfiguration(
            host=host, image=image, executable=executable, allow_rootful=allow_rootful
        )
    )
    policy = SandboxPolicy(
        workspace=True,
        read_only_root=False,
        required_capabilities=(Capability.WORKSPACE, Capability.SNAPSHOTS),
    )
    with tempfile.TemporaryDirectory() as directory:
        store = LocalArtifactStore(LocalArtifactStoreConfiguration(directory))
        async with Sandbox(SandboxConfiguration(backend=backend, artifact_store=store)) as sandbox:
            async with await sandbox.create(SandboxCreateRequest(policy=policy)) as first:
                await first.run(
                    ExecutionRequest(
                        argv=("/bin/sh", "-c", "echo 'state from run 1' > notes.txt"),
                        cwd="/workspace",
                    )
                )
                again = await first.run(
                    ExecutionRequest(argv=("/bin/cat", "notes.txt"), cwd="/workspace")
                )
                print(f"Second execution reads: {again.stdout.decode().strip()}")
                workspace = await first.snapshot(SnapshotRequest("workspace.tar"))
                print(f"Workspace snapshot sha256: {workspace.sha256[:16]}...")
                handle = await first.start(ExecutionRequest(argv=("/bin/sh", "-c", _WRITER)))
                stream = handle.output()
                async for chunk in stream:
                    if chunk.stream == "stdout" and b"ready" in chunk.data:
                        break
                else:
                    raise RuntimeError("the workload exited before it was ready")
                root = await handle.snapshot_container(ContainerSnapshotRequest("root.tar"))
                print(f"Root snapshot of the running workload: {root.sha256[:16]}...")
                await handle.cancel(CancellationRequest())
                async for _ in stream:
                    pass
            # The restored instance keeps the default read-only root.
            restored_policy = SandboxPolicy(workspace=True)
            async with await sandbox.create(
                SandboxCreateRequest(
                    policy=restored_policy,
                    workspace_snapshot="workspace.tar",
                    container_snapshot="root.tar",
                )
            ) as second:
                result = await second.run(
                    ExecutionRequest(
                        argv=(
                            "/bin/sh",
                            "-c",
                            "cat /workspace/notes.txt /var/tmp/app/state.txt; "
                            "touch /workspace/new && echo workspace-writable; "
                            "touch /var/tmp/app/new 2>/dev/null && echo writable || echo read-only",
                        )
                    )
                )
                lines = result.stdout.decode().splitlines()
                expected = ["state from run 1", "model weights v1", "workspace-writable"]
                if lines != [*expected, "read-only"]:
                    raise RuntimeError(f"the snapshots were not restored: {lines!r}")
                print(f"New instance reads: {lines[0]} / {lines[1]}")
                print(f"Restored workspace is writable; restored root is: {lines[3]}")
    # Closing raises TerminationVerificationError if any owned resource survived.
    print("Owned containers, volumes and imported image removed: True")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", required=True, help="Explicit Docker API endpoint")
    parser.add_argument("--image", required=True, help="Local image containing /bin/sh")
    parser.add_argument("--executable", help="Path to the docker CLI")
    parser.add_argument(
        "--allow-rootful", action="store_true", help="Explicit privileged-engine opt-in"
    )
    arguments = parser.parse_args()
    asyncio.run(
        main(arguments.host, arguments.image, arguments.executable, arguments.allow_rootful)
    )
