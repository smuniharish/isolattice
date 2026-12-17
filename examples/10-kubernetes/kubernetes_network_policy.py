"""Deny Pod networking, then allow one egress destination, with verified NetworkPolicy."""

import argparse
import asyncio

from isolattice import (
    Capability,
    EgressRule,
    ExecutionRequest,
    KubernetesBackend,
    KubernetesBackendConfiguration,
    NetworkAccess,
    Sandbox,
    SandboxConfiguration,
    SandboxCreateRequest,
    SandboxPolicy,
)

# Each destination is a literal IP and port: an allowlist never resolves names.
# Destinations are probed in parallel; "open" needs one of three connections to succeed.
PROBE = (
    "{ i=0; for target in 1.1.1.1:443 1.1.1.1:80 1.0.0.1:443 "
    '"$KUBERNETES_SERVICE_HOST:$KUBERNETES_SERVICE_PORT"; do i=$((i+1)); '
    "( state=denied; for attempt in 1 2 3; do "
    'if nc -w 3 "${target%:*}" "${target#*:}" </dev/null >/dev/null 2>&1; '
    'then state=open; break; fi; done; echo "$i $target=$state" ) & done; wait; } '
    "| sort -n | cut -d ' ' -f 2"
)


async def probe(sandbox: Sandbox, policy: SandboxPolicy) -> list[str]:
    async with await sandbox.create(SandboxCreateRequest(policy=policy)) as instance:
        result = await instance.run(ExecutionRequest(argv=("/bin/sh", "-c", PROBE)))
    if result.exit_code != 0 or not result.termination.resources_released:
        raise RuntimeError("Kubernetes network execution or owned cleanup failed")
    return [line.split("=", 1)[1] for line in result.stdout.decode().splitlines()]


async def main(
    kubeconfig: str, context: str, namespace: str, image: str, executable: str | None
) -> None:
    backend = KubernetesBackend(
        KubernetesBackendConfiguration(
            kubeconfig=kubeconfig,
            context=context,
            namespace=namespace,
            image=image,
            executable=executable,
            # Any image on the node with /bin/sh and nc; Alpine's BusyBox provides both.
            network_probe_image=image,
        )
    )
    async with Sandbox(SandboxConfiguration(backend=backend)) as sandbox:
        (report,) = await sandbox.discover()
        if not report.available:
            raise RuntimeError(f"Kubernetes backend is unavailable: {report.error}")
        print("Backend:", report.name)
        print("Allowlist:", report.capabilities[Capability.NETWORK_ALLOWLIST].state.value)

        denied = await probe(sandbox, SandboxPolicy(network=NetworkAccess.NONE))
        if denied != ["denied"] * 4:
            raise RuntimeError(f"network=NONE left a destination reachable: {denied}")
        print("network=none:", ", ".join(denied))

        allowlist = SandboxPolicy(
            network=NetworkAccess.ALLOWLIST,
            egress_allowlist=(EgressRule("1.1.1.1/32", ports=(443,)),),
            required_capabilities=(Capability.NETWORK_ALLOWLIST,),
        )
        allowed = await probe(sandbox, allowlist)
        if allowed != ["open", "denied", "denied", "denied"]:
            raise RuntimeError(f"the allowlist was not enforced exactly: {allowed}")
        print("network=allowlist:", ", ".join(allowed))
        print("Owned Pods released: True")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--kubeconfig", required=True, help="Explicit kubeconfig file")
    parser.add_argument("--context", required=True, help="Explicit kubeconfig context")
    parser.add_argument("--namespace", required=True, help="Dedicated, already-created namespace")
    parser.add_argument("--image", required=True, help="Image already on the node with sh and nc")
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
