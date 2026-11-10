"""Share an owned PersistentVolumeClaim workspace between Pods and release it by UID."""

import argparse
import asyncio
import json
import shutil
import uuid

from isolattice import (
    Capability,
    ExecutionRequest,
    KubernetesBackend,
    NetworkAccess,
    Sandbox,
    SandboxPolicy,
    TerminationPolicy,
)

WORKSPACE_BYTES = 64 * 2**20


async def kubectl(base: tuple[str, ...], *args: str) -> bytes:
    process = await asyncio.create_subprocess_exec(
        *base, *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    async with asyncio.timeout(60):
        stdout, stderr = await process.communicate()
    if process.returncode != 0:
        raise RuntimeError(f"kubectl {args[0]} failed: {stderr.decode(errors='replace')}")
    return stdout


async def claims(base: tuple[str, ...], sandbox_id: str) -> list[str]:
    stdout = await kubectl(
        base, "get", "pvc", f"--selector=io.isolattice.sandbox={sandbox_id}", "-o", "json"
    )
    return [item["metadata"]["name"] for item in json.loads(stdout)["items"]]


async def main(
    kubeconfig: str,
    context: str,
    namespace: str,
    image: str,
    executable: str | None,
    storage_class: str | None,
) -> None:
    client = executable or shutil.which("kubectl")
    if client is None:
        raise RuntimeError("kubectl was not found; pass --executable")
    base = (
        client,
        f"--kubeconfig={kubeconfig}",
        f"--context={context}",
        f"--namespace={namespace}",
    )
    backend = KubernetesBackend(
        kubeconfig=kubeconfig,
        context=context,
        namespace=namespace,
        image=image,
        executable=executable,
        workspace_bytes=WORKSPACE_BYTES,
        workspace_storage_class=storage_class,
    )
    policy = SandboxPolicy(
        network=NetworkAccess.ENABLED,
        workspace=True,
        required_capabilities=(Capability.WORKSPACE,),
        execution_timeout=120,
    )
    async with Sandbox(backend=backend) as sandbox:
        (report,) = await sandbox.discover()
        if not report.available:
            raise RuntimeError(f"Kubernetes backend is unavailable: {report.error}")
        print("Backend:", report.name)
        print("Workspace:", report.capabilities[Capability.WORKSPACE].state.value)
        async with await sandbox.create(policy=policy) as instance:
            sandbox_id = instance.sandbox_id
            print("Workspace path:", instance.workspace_path)
            write = await instance.run(
                ExecutionRequest(
                    argv=(
                        "/bin/sh",
                        "-c",
                        'echo "written by $(hostname)" > /workspace/note; echo "uid=$(id -u)"',
                    )
                )
            )
            read = await instance.run(
                ExecutionRequest(argv=("/bin/sh", "-c", 'cat /workspace/note; echo "$(hostname)"'))
            )
            note, reader = read.stdout.decode().splitlines()
            writer = note.removeprefix("written by ")
            if write.exit_code != 0 or read.exit_code != 0 or writer == reader:
                raise RuntimeError("the workspace did not persist between separate Pods")
            print(write.stdout.decode().strip())
            print("Second Pod read the first Pod's file: True")
            if await claims(base, sandbox_id) != [f"isolattice-{sandbox_id}-workspace"]:
                raise RuntimeError("the owned workspace claim is missing")
        remaining = await claims(base, sandbox_id)
        print("Owned claim released on close:", not remaining)
        if remaining:
            raise RuntimeError("the owned workspace claim remains after close")

    # A crashed owner leaves its claim behind; reconcile releases it by owner and UID.
    orphan = uuid.uuid4().hex
    await backend.prepare(policy, orphan)
    if await claims(base, orphan) != [f"isolattice-{orphan}-workspace"]:
        raise RuntimeError("the simulated orphan claim was not created")
    await backend.reconcile(orphan, TerminationPolicy())
    remaining = await claims(base, orphan)
    print("Orphaned claim reconciled:", not remaining)
    if remaining:
        raise RuntimeError("reconcile left the orphaned workspace claim")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--kubeconfig", required=True, help="Explicit kubeconfig file")
    parser.add_argument("--context", required=True, help="Explicit kubeconfig context")
    parser.add_argument("--namespace", required=True, help="Dedicated, already-created namespace")
    parser.add_argument("--image", required=True, help="Image already on the node with /bin/sh")
    parser.add_argument("--executable", help="kubectl path when not on PATH")
    parser.add_argument("--storage-class", help="StorageClass for the claim (default: namespace)")
    arguments = parser.parse_args()
    asyncio.run(
        main(
            arguments.kubeconfig,
            arguments.context,
            arguments.namespace,
            arguments.image,
            arguments.executable,
            arguments.storage_class,
        )
    )
