"""Expose host directories through verified bind mounts and opt in to networking."""

import argparse
import asyncio
import shutil
import tempfile
import uuid
from pathlib import Path

from isolattice import (
    BindMount,
    ExecutionRequest,
    NetworkAccess,
    PodmanBackend,
    PodmanBackendConfiguration,
    Sandbox,
    SandboxConfiguration,
    SandboxCreateRequest,
    SandboxPolicy,
)

PROBE = (
    "cat /data/input.txt; "
    "if touch /data/changed 2>/dev/null; then echo 'Read-only mount: writable'; "
    "else echo 'Read-only mount: write denied'; fi; "
    "wc -c < /data/input.txt > /output/size.txt && echo 'Output mount: written'; "
    "if /sbin/ip route | grep -q default; then echo 'Network: default route present'; "
    "else echo 'Network: no route'; fi"
)


async def main(connection: str, image: str, root: Path) -> None:
    data = root / "data"
    output = root / "output"
    data.mkdir()
    output.mkdir()
    # The rootless workload runs as a mapped nobody user, not as the host owner.
    output.chmod(0o777)
    (data / "input.txt").write_bytes(b"report input\n")
    policy = SandboxPolicy(
        network=NetworkAccess.ENABLED,
        mounts=(
            BindMount(str(data), "/data"),
            BindMount(str(output), "/output", read_only=False),
        ),
        execution_timeout=60,
    )
    backend = PodmanBackend(PodmanBackendConfiguration(connection=connection, image=image))
    async with Sandbox(SandboxConfiguration(backend=backend)) as sandbox:
        async with await sandbox.create(SandboxCreateRequest(policy=policy)) as instance:
            result = await instance.run(ExecutionRequest(argv=("/bin/sh", "-c", PROBE)))
        if result.exit_code != 0 or not result.termination.resources_released:
            raise RuntimeError("mounted execution or owned cleanup failed")
        print(result.stdout.decode(), end="")
        print("Host file unchanged:", not (data / "changed").exists())
        print("Size written to host:", (output / "size.txt").read_bytes().decode().strip())
        async with await sandbox.create(SandboxCreateRequest(policy=SandboxPolicy())) as instance:
            isolated = await instance.run(ExecutionRequest(argv=("/sbin/ip", "route")))
        print("Default policy routes:", isolated.stdout.decode().strip() or "none")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--connection", required=True, help="Explicit rootless Podman connection")
    parser.add_argument("--image", required=True, help="Already-local image containing /bin/sh")
    arguments = parser.parse_args()
    # tempfile.mkdtemp() is owner-only; on Windows the Podman machine could not read it.
    workdir = Path(tempfile.gettempdir()) / f"isolattice-mounts-{uuid.uuid4().hex}"
    workdir.mkdir()
    try:
        asyncio.run(main(arguments.connection, arguments.image, workdir))
    finally:
        shutil.rmtree(workdir)
