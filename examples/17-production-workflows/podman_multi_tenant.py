"""Charge two tenants' sandboxes against shared per-tenant quotas.

One ``QuotaResourceController`` is injected into a ``Sandbox`` owner per tenant.
Each tenant may hold two instances and 256 MiB of claimed memory at a time; a
claim beyond either limit is refused with ``SandboxQuotaError`` before any
container is created, and a policy with no memory limit is refused because its
use could not be counted. One tenant hitting its quota never affects another,
and a claim is returned only after its instance's cleanup was verified.
"""

from __future__ import annotations

import argparse
import asyncio

from isolattice import (
    ExecutionRequest,
    PodmanBackend,
    PodmanBackendConfiguration,
    QuotaConfiguration,
    QuotaResourceController,
    QuotaUsageRequest,
    Sandbox,
    SandboxConfiguration,
    SandboxCreateRequest,
    SandboxPolicy,
    SandboxQuotaError,
)

MIB = 1024 * 1024
# A claim is the worst case a policy permits: memory per execution times its
# concurrent executions, so one execution per instance claims 128 MiB.
POLICY = SandboxPolicy(memory_bytes=128 * MIB, max_concurrent_executions=1, execution_timeout=60)


async def main(connection: str, image: str) -> None:
    quotas = QuotaResourceController(
        QuotaConfiguration(max_instances=2, max_memory_bytes=256 * MIB)
    )
    backend = PodmanBackend(PodmanBackendConfiguration(connection=connection, image=image))
    async with (
        Sandbox(
            SandboxConfiguration(backend=backend, resource_controller=quotas, tenant="acme")
        ) as acme,
        Sandbox(
            SandboxConfiguration(backend=backend, resource_controller=quotas, tenant="globex")
        ) as globex,
    ):
        async with (
            await acme.create(SandboxCreateRequest(policy=POLICY)) as first,
            await acme.create(SandboxCreateRequest(policy=POLICY)) as second,
        ):
            print("acme usage:", quotas.usage(QuotaUsageRequest("acme"))[:2])
            try:
                await acme.create(SandboxCreateRequest(policy=POLICY))
            except SandboxQuotaError:
                print("acme third instance: refused")
            else:
                raise RuntimeError("the instance quota was not enforced")
            async with await globex.create(SandboxCreateRequest(policy=POLICY)) as other:
                results = await asyncio.gather(
                    first.run(ExecutionRequest(argv=("/bin/echo", "acme-1"))),
                    second.run(ExecutionRequest(argv=("/bin/echo", "acme-2"))),
                    other.run(ExecutionRequest(argv=("/bin/echo", "globex-1"))),
                )
                print("globex unaffected:", quotas.usage(QuotaUsageRequest("globex"))[0] == 1)
        if not all(result.termination.resources_released for result in results):
            raise RuntimeError("a tenant execution was not released")
        print("Outputs:", ", ".join(result.stdout.decode().strip() for result in results))
        print("acme usage after release:", quotas.usage(QuotaUsageRequest("acme"))[:2])
        try:
            await acme.create(SandboxCreateRequest(policy=SandboxPolicy(execution_timeout=60)))
        except SandboxQuotaError:
            print("Unbounded memory claim: refused")
        else:
            raise RuntimeError("an unbounded claim was admitted")
        async with await acme.create(SandboxCreateRequest(policy=POLICY)) as again:
            result = await again.run(ExecutionRequest(argv=("/bin/echo", "acme-again")))
        print("acme admitted again:", result.stdout.decode().strip())


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--connection", required=True, help="rootless Podman connection name")
    parser.add_argument("--image", required=True, help="local image containing /bin/echo")
    arguments = parser.parse_args()
    asyncio.run(main(arguments.connection, arguments.image))
