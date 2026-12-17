"""Cap a persistent workspace with a size-limited tmpfs volume on Podman."""

import argparse
import asyncio

from isolattice import (
    Capability,
    ExecutionRequest,
    PodmanBackend,
    PodmanBackendConfiguration,
    Sandbox,
    SandboxConfiguration,
    SandboxCreateRequest,
    SandboxPolicy,
)

CAP = 4 * 1024 * 1024
FILL = (
    "dd if=/dev/zero of=/workspace/fill bs=1024 count=8192 2>/dev/null; echo rc=$?; "
    "wc -c < /workspace/fill; rm /workspace/fill"
)


async def main(connection: str, image: str, allow_rootful: bool = False) -> None:
    backend = PodmanBackend(
        PodmanBackendConfiguration(connection=connection, image=image, allow_rootful=allow_rootful)
    )
    policy = SandboxPolicy(
        workspace=True,
        workspace_bytes=CAP,
        required_capabilities=(Capability.WORKSPACE, Capability.DISK_LIMIT),
    )
    async with (
        Sandbox(SandboxConfiguration(backend=backend)) as sandbox,
        await sandbox.create(SandboxCreateRequest(policy=policy)) as instance,
    ):
        saved = await instance.run(
            ExecutionRequest(argv=("/bin/sh", "-c", "printf notes > /workspace/notes.txt"))
        )
        filled = await instance.run(ExecutionRequest(argv=("/bin/sh", "-c", FILL)))
        status, size = filled.stdout.decode().split()
        if saved.exit_code != 0 or status == "rc=0" or int(size) > CAP:
            raise RuntimeError("the workspace cap was not enforced")
        print(f"Write of 8 MiB into a {CAP // 2**20} MiB workspace: refused")
        print(f"Bytes written before the cap: {int(size) <= CAP}")
        kept = await instance.run(ExecutionRequest(argv=("/bin/cat", "/workspace/notes.txt")))
        if kept.stdout != b"notes":
            raise RuntimeError("the workspace did not persist between executions")
        print("Workspace persisted between executions: True")
    print("Workspace volume and holder pod released: True")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--connection", required=True, help="Explicit Podman connection")
    parser.add_argument("--image", required=True, help="Local image containing /bin/sh and dd")
    parser.add_argument(
        "--allow-rootful", action="store_true", help="Explicit privileged-engine opt-in"
    )
    arguments = parser.parse_args()
    asyncio.run(main(arguments.connection, arguments.image, arguments.allow_rootful))
