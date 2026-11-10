"""Run each execution as a single-attempt Kubernetes Job and reconcile an orphaned one."""

import argparse
import asyncio
import json
import re
import shutil

from isolattice import (
    ExecutionRequest,
    KubernetesBackend,
    NetworkAccess,
    Sandbox,
    SandboxPolicy,
    TerminationPolicy,
)


async def kubectl(base: tuple[str, ...], *args: str) -> bytes:
    process = await asyncio.create_subprocess_exec(
        *base, *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    async with asyncio.timeout(60):
        stdout, stderr = await process.communicate()
    if process.returncode != 0:
        raise RuntimeError(f"kubectl {args[0]} failed: {stderr.decode(errors='replace')}")
    return stdout


async def owned(base: tuple[str, ...], sandbox_id: str) -> list[str]:
    stdout = await kubectl(
        base, "get", "jobs,pods", f"--selector=io.isolattice.sandbox={sandbox_id}", "-o", "json"
    )
    return [item["metadata"]["name"] for item in json.loads(stdout)["items"]]


async def main(
    kubeconfig: str, context: str, namespace: str, image: str, executable: str | None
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
        workload="job",
    )
    async with Sandbox(backend=backend) as sandbox:
        (report,) = await sandbox.discover()
        if not report.available:
            raise RuntimeError(f"Kubernetes Job backend is unavailable: {report.error}")
        print("Backend:", report.name)
        print("Workload: one batch/v1 Job per execution, backoffLimit 0")
        policy = SandboxPolicy(network=NetworkAccess.ENABLED, execution_timeout=120)
        async with await sandbox.create(policy=policy) as instance:
            result = await instance.run(
                ExecutionRequest(argv=("/bin/sh", "-c", 'echo "uid=$(id -u)"; hostname'))
            )
            uid, hostname = result.stdout.decode().splitlines()
            # The Job controller names its Pod after the Job plus a generated suffix.
            if (
                result.exit_code != 0
                or uid != "uid=65534"
                or re.fullmatch(r"isolattice-[0-9a-f]{32}-[a-z0-9]{5}", hostname) is None
                or result.termination.state != "terminated"
                or not result.termination.resources_released
            ):
                raise RuntimeError("Kubernetes Job execution or owned cleanup failed")
            print(uid)
            print("Pod created by the Job controller: True")
            print("Owned Job released:", result.termination.resources_released)
            if await owned(base, instance.sandbox_id):
                raise RuntimeError("an owned Job or Pod remains after the execution")
            print("Owned Jobs and Pods remaining: 0")
            # After a crash, reconcile releases any Job still labelled for the sandbox.
            reports = await backend.reconcile(instance.sandbox_id, TerminationPolicy())
            print("Orphans reconciled after a clean run:", len(reports))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--kubeconfig", required=True, help="Explicit kubeconfig file")
    parser.add_argument("--context", required=True, help="Explicit kubeconfig context")
    parser.add_argument("--namespace", required=True, help="Dedicated, already-created namespace")
    parser.add_argument("--image", required=True, help="Image already on the node with /bin/sh")
    parser.add_argument("--executable", help="kubectl path when not on PATH")
    arguments = parser.parse_args()
    asyncio.run(
        main(
            arguments.kubeconfig,
            arguments.context,
            arguments.namespace,
            arguments.image,
            arguments.executable,
        )
    )
