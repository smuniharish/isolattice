"""Opt-in real Kubernetes tests; a skipped test is not enforcement evidence."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import os
import re
import secrets
import shutil
import sys
import uuid
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from isolattice import (
    CancellationRequest,
    Capability,
    CapabilityState,
    EgressRule,
    ExecutionRequest,
    KubernetesBackend,
    KubernetesBackendConfiguration,
    NetworkAccess,
    Sandbox,
    SandboxCapabilityError,
    SandboxConfiguration,
    SandboxCreateRequest,
    SandboxError,
    SandboxPolicy,
    SandboxTimeoutError,
    TerminationPolicy,
    TerminationVerificationError,
)
from isolattice.backend import (
    BackendSession,
    Boundary,
    BoundaryCreationRequest,
    RecoverablePreparationRequest,
    RecoverableReconciliationRequest,
    RecoveryContext,
    RecoveryResource,
)
from isolattice.backends import kubernetes

if TYPE_CHECKING:
    from isolattice.remote._journal import Journal

pytestmark = pytest.mark.kubernetes

KubernetesConfig = tuple[str, str, str, str, str | None]


def fast_termination() -> TerminationPolicy:
    return TerminationPolicy(
        graceful_timeout=1,
        force_timeout=30,
        verification_interval=0.25,
        retry_delay=0.25,
        total_timeout=120,
    )


def backend_for(config: KubernetesConfig, **kwargs: Any) -> KubernetesBackend:
    kubeconfig, context, namespace, image, executable = config
    return KubernetesBackend(
        KubernetesBackendConfiguration(
            kubeconfig=kubeconfig,
            context=context,
            namespace=namespace,
            image=image,
            executable=executable,
            command_timeout=30,
            **kwargs,
        )
    )


def policy(*, network: NetworkAccess = NetworkAccess.ENABLED, **kwargs: Any) -> SandboxPolicy:
    return SandboxPolicy(
        network=network,
        termination=fast_termination(),
        **kwargs,
    )


async def kubectl(config: KubernetesConfig, *args: str, stdin: bytes | None = None) -> bytes:
    kubeconfig, context, namespace, _, executable = config
    client = executable or shutil.which("kubectl")
    assert client is not None
    process = await asyncio.create_subprocess_exec(
        client,
        f"--kubeconfig={kubeconfig}",
        f"--context={context}",
        f"--namespace={namespace}",
        *args,
        stdin=asyncio.subprocess.PIPE if stdin is not None else asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    async with asyncio.timeout(60):
        stdout, stderr = await process.communicate(stdin)
    assert process.returncode == 0, stderr
    return stdout


async def owned(config: KubernetesConfig, kind: str) -> set[str]:
    stdout = await kubectl(
        config, "get", kind, f"--selector={kubernetes._OWNER_LABEL}", "--output=json"
    )
    return {item["metadata"]["uid"] for item in json.loads(stdout)["items"]}


async def owned_pods(config: KubernetesConfig) -> set[str]:
    return await owned(config, "pods")


def journal_for(path: Path) -> Journal:
    pytest.importorskip("aiohttp", minversion="3.14.5")
    from isolattice.remote._journal import Journal

    return Journal(path)


async def prepare_journaled(
    backend: KubernetesBackend, journal: Journal, sandbox_id: str, requested: SandboxPolicy
) -> BackendSession:
    token = secrets.token_hex(32)
    await journal.begin_operation("tester", uuid.uuid4().hex, "digest", sandbox_id)
    backend_name = f"{type(backend).__module__}:{type(backend).__qualname__}"
    await journal.begin_recovery(sandbox_id, backend_name, token)

    async def record(resource: RecoveryResource) -> None:
        await journal.record_resource(sandbox_id, resource)

    session = await backend.prepare_recoverable(
        RecoverablePreparationRequest(requested, sandbox_id, RecoveryContext(token, record))
    )
    await journal.recovery_ready(sandbox_id)
    return session


async def create_journaled_boundary(
    session: BackendSession, journal: Journal, sandbox_id: str, execution_id: str
) -> Boundary:
    await journal.begin_boundary(sandbox_id, execution_id)
    registered: list[Boundary] = []
    boundary = await session.create_boundary(
        BoundaryCreationRequest(
            ExecutionRequest(("/bin/sleep", "600")), sandbox_id, execution_id, registered.append
        )
    )
    assert registered == [boundary]
    await journal.record_boundary(
        sandbox_id,
        execution_id,
        session.recovery_boundary_kind(),
        boundary.name,
        boundary.boundary_id,
    )
    return boundary


async def wait_policies_released(config: KubernetesConfig, before: set[str]) -> None:
    # Also allow asynchronous API disappearance after UID-preconditioned deletion.
    async with asyncio.timeout(60):
        while True:
            if await owned(config, "networkpolicies") == before:
                return
            await asyncio.sleep(1)


def network_backend(config: KubernetesConfig, **kwargs: Any) -> KubernetesBackend:
    return backend_for(config, network_probe_image=config[3], **kwargs)


# Destinations are probed in parallel; "open" needs one of three connections to succeed.
NETWORK_PROBE = (
    "{ i=0; for target in 1.1.1.1:443 1.1.1.1:80 1.0.0.1:443 "
    '"$KUBERNETES_SERVICE_HOST:$KUBERNETES_SERVICE_PORT"; do i=$((i+1)); '
    "( state=denied; for attempt in 1 2 3; do "
    'if nc -w 3 "${target%:*}" "${target#*:}" </dev/null >/dev/null 2>&1; '
    'then state=open; break; fi; done; echo "$i $state" ) & done; wait; } '
    "| sort -n | cut -d ' ' -f 2"
)


def test_real_restricted_execution_io_and_cleanup(
    kubernetes_config: KubernetesConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ISOLATTICE_HOST_SECRET", f"host-only-{uuid.uuid4().hex}")
    script = (
        'printf "USER=%s:%s\\n" "$(id -u)" "$(id -g)"; '
        'IFS= read -r line; printf "INPUT=%s\\n" "$line"; '
        'printf "EXPLICIT=%s\\n" "$ISOLATTICE_EXPLICIT"; '
        'printf "HOST_SECRET=%s\\n" "${ISOLATTICE_HOST_SECRET-unset}"; '
        'printf "TOKEN=%s\\n" "$(ls /var/run/secrets 2>/dev/null || echo none)"; '
        "if touch /isolattice-readonly-probe 2>/dev/null; "
        "then echo WRITE_ALLOWED; else echo WRITE_DENIED; fi; "
        """awk '/^(CapEff|CapBnd|NoNewPrivs|Seccomp):/ { print $1 $2 }' /proc/self/status; """
        'printf "CWD=%s\\n" "$(pwd)"; '
        "printf warning >&2; exit 7"
    )

    async def check() -> None:
        before = await owned_pods(kubernetes_config)
        async with Sandbox(SandboxConfiguration(backend=backend_for(kubernetes_config))) as sandbox:
            (report,) = await sandbox.discover()
            assert report.available, report.error
            assert report.name == "kubernetes"
            assert (
                report.capabilities[Capability.NETWORK_ISOLATION].state
                is CapabilityState.UNSUPPORTED
            )
            async with await sandbox.create(SandboxCreateRequest(policy=policy())) as instance:
                result = await instance.run(
                    ExecutionRequest(
                        ("/bin/sh", "-c", script),
                        cwd="/etc",
                        environment={"ISOLATTICE_EXPLICIT": "visible"},
                        stdin=b"from-host\n",
                    )
                )
        assert result.exit_code == 7
        assert result.stderr == b"warning"
        lines = result.stdout.decode().splitlines()
        assert lines == [
            "USER=65534:65534",
            "INPUT=from-host",
            "EXPLICIT=visible",
            "HOST_SECRET=unset",
            "TOKEN=none",
            "WRITE_DENIED",
            "CapEff:0000000000000000",
            "CapBnd:0000000000000000",
            "NoNewPrivs:1",
            "Seccomp:2",
            "CWD=/etc",
        ]
        assert await owned_pods(kubernetes_config) == before

    asyncio.run(check())


def test_real_memory_cpu_and_scratch_limits(kubernetes_config: KubernetesConfig) -> None:
    script = (
        "cat /sys/fs/cgroup/memory.max /sys/fs/cgroup/memory.swap.max /sys/fs/cgroup/cpu.max; "
        "dd if=/dev/zero of=/tmp/fill bs=4096 count=4096 2>/dev/null; "
        'printf "DD=%s\\n" "$?"; printf "SIZE=%s\\n" "$(wc -c < /tmp/fill)"'
    )

    async def check() -> None:
        before = await owned_pods(kubernetes_config)
        limited = policy(
            memory_bytes=64 * 2**20,
            cpu_cores=0.25,
            scratch_bytes=8 * 2**20,
            required_capabilities=(Capability.MEMORY_LIMIT, Capability.CPU_LIMIT),
        )
        async with (
            Sandbox(SandboxConfiguration(backend=backend_for(kubernetes_config))) as sandbox,
            await sandbox.create(SandboxCreateRequest(policy=limited)) as instance,
        ):
            result = await instance.run(ExecutionRequest(("/bin/sh", "-c", script)))
        assert result.exit_code == 0, result.stderr
        assert result.stdout.decode().splitlines() == [
            str(64 * 2**20),
            "0",
            "25000 100000",
            "DD=1",
            f"SIZE={8 * 2**20}",
        ]
        assert await owned_pods(kubernetes_config) == before

    asyncio.run(check())


def test_real_timeout_deletes_the_pod(kubernetes_config: KubernetesConfig) -> None:
    async def check() -> None:
        before = await owned_pods(kubernetes_config)
        async with (
            Sandbox(SandboxConfiguration(backend=backend_for(kubernetes_config))) as sandbox,
            await sandbox.create(SandboxCreateRequest(policy=policy())) as instance,
        ):
            with pytest.raises(SandboxTimeoutError):
                await instance.run(ExecutionRequest(("/bin/sleep", "300"), timeout=3))
        assert await owned_pods(kubernetes_config) == before

    asyncio.run(check())


def test_real_prelude_rejection_fails_closed(
    kubernetes_config: KubernetesConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = kubernetes._Limits.checks

    def wrong_user(self: kubernetes._Limits, *, await_start: bool) -> object:
        return dataclasses.replace(original(self, await_start=await_start), uid=0)

    monkeypatch.setattr(kubernetes._Limits, "checks", wrong_user)

    async def check() -> None:
        before = await owned_pods(kubernetes_config)
        async with (
            Sandbox(SandboxConfiguration(backend=backend_for(kubernetes_config))) as sandbox,
            await sandbox.create(SandboxCreateRequest(policy=policy())) as instance,
        ):
            with pytest.raises(SandboxCapabilityError, match="prelude rejected"):
                await instance.run(ExecutionRequest(("/bin/echo", "never")))
        assert await owned_pods(kubernetes_config) == before

    asyncio.run(check())


def test_real_concurrent_executions_are_separate_pods(
    kubernetes_config: KubernetesConfig,
) -> None:
    async def check() -> None:
        before = await owned_pods(kubernetes_config)
        async with (
            Sandbox(SandboxConfiguration(backend=backend_for(kubernetes_config))) as sandbox,
            await sandbox.create(SandboxCreateRequest(policy=policy())) as instance,
        ):
            results = await asyncio.gather(
                *(
                    instance.run(
                        ExecutionRequest(("/bin/sh", "-c", f"cat /etc/hostname; exit {code}"))
                    )
                    for code in (1, 2, 3)
                )
            )
        assert [result.exit_code for result in results] == [1, 2, 3]
        assert len({result.stdout for result in results}) == 3
        assert await owned_pods(kubernetes_config) == before

    asyncio.run(check())


def test_real_network_policy_deny_and_allowlist(kubernetes_config: KubernetesConfig) -> None:
    async def check() -> None:
        pods = await owned_pods(kubernetes_config)
        policies = await owned(kubernetes_config, "networkpolicies")
        results: dict[NetworkAccess, list[str]] = {}
        async with Sandbox(
            SandboxConfiguration(backend=network_backend(kubernetes_config))
        ) as sandbox:
            (report,) = await sandbox.discover()
            assert (
                report.capabilities[Capability.NETWORK_ALLOWLIST].state is CapabilityState.SUPPORTED
            )
            for network, rules in (
                (NetworkAccess.ENABLED, ()),
                (NetworkAccess.NONE, ()),
                (NetworkAccess.ALLOWLIST, (EgressRule("1.1.1.1/32", ports=(443,)),)),
            ):
                async with await sandbox.create(
                    SandboxCreateRequest(policy=policy(network=network, egress_allowlist=rules))
                ) as instance:
                    result = await instance.run(ExecutionRequest(("/bin/sh", "-c", NETWORK_PROBE)))
                assert result.exit_code == 0, result.stderr
                results[network] = result.stdout.decode().split()
        # The unrestricted run proves every destination is reachable without a policy.
        assert results[NetworkAccess.ENABLED] == ["open"] * 4
        assert results[NetworkAccess.NONE] == ["denied"] * 4
        assert results[NetworkAccess.ALLOWLIST] == ["open", "denied", "denied", "denied"]
        assert await owned_pods(kubernetes_config) == pods
        await wait_policies_released(kubernetes_config, policies)

    asyncio.run(check())


def test_real_foreign_network_policy_is_rejected(kubernetes_config: KubernetesConfig) -> None:
    name = f"foreign-allow-{uuid.uuid4().hex[:8]}"
    foreign = {
        "apiVersion": "networking.k8s.io/v1",
        "kind": "NetworkPolicy",
        "metadata": {"name": name},
        "spec": {"podSelector": {}, "policyTypes": ["Egress"], "egress": [{}]},
    }

    async def check() -> None:
        pods = await owned_pods(kubernetes_config)
        await kubectl(
            kubernetes_config, "create", "--filename=-", stdin=json.dumps(foreign).encode()
        )
        try:
            async with (
                Sandbox(
                    SandboxConfiguration(backend=network_backend(kubernetes_config))
                ) as sandbox,
                await sandbox.create(
                    SandboxCreateRequest(policy=policy(network=NetworkAccess.NONE))
                ) as instance,
            ):
                with pytest.raises(SandboxCapabilityError, match="additive"):
                    await instance.run(ExecutionRequest(("/bin/true",)))
        finally:
            await kubectl(kubernetes_config, "delete", "networkpolicy", name, "--wait=true")
        assert await owned_pods(kubernetes_config) == pods

    asyncio.run(check())


async def schedulable_nodes(config: KubernetesConfig) -> list[str]:
    nodes = json.loads(await kubectl(config, "get", "nodes", "--output=json"))["items"]
    return sorted(
        node["metadata"]["name"]
        for node in nodes
        if not node["spec"].get("unschedulable")
        and not any(
            taint.get("effect") in ("NoSchedule", "NoExecute")
            for taint in node["spec"].get("taints") or ()
        )
    )


async def owned_pod(config: KubernetesConfig, sandbox_id: str) -> dict[str, Any]:
    stdout = await kubectl(
        config, "get", "pods", f"--selector={kubernetes._OWNER_LABEL}={sandbox_id}", "-o", "json"
    )
    (pod,) = json.loads(stdout)["items"]
    return pod


def test_real_service_account_and_node_pinning(
    kubernetes_config: KubernetesConfig, kubernetes_multinode: bool
) -> None:
    account = f"isolattice-workload-{uuid.uuid4().hex[:8]}"

    async def check() -> None:
        nodes = await schedulable_nodes(kubernetes_config)
        assert nodes
        if kubernetes_multinode:
            assert len(nodes) >= 2, nodes
        target = nodes[-1]
        pods = await owned_pods(kubernetes_config)
        await kubectl(kubernetes_config, "create", "serviceaccount", account)
        try:
            kubeconfig, context, namespace, image, executable = kubernetes_config
            pinned = KubernetesBackend(
                KubernetesBackendConfiguration(
                    kubeconfig=kubeconfig,
                    context=context,
                    namespace=namespace,
                    image=image,
                    executable=executable,
                    command_timeout=30,
                    service_account=account,
                    node_selector={"kubernetes.io/hostname": target},
                )
            )
            async with (
                Sandbox(SandboxConfiguration(backend=pinned)) as sandbox,
                await sandbox.create(SandboxCreateRequest(policy=policy())) as instance,
            ):
                handle = await instance.start(
                    ExecutionRequest(
                        (
                            "/bin/sh",
                            "-c",
                            "test ! -e /var/run/secrets/kubernetes.io/serviceaccount"
                            " && echo READY && sleep 120",
                        ),
                        timeout=180,
                    )
                )
                output = b""
                async for chunk in handle.output():
                    output += chunk.data
                    if b"READY" in output:
                        break
                assert b"READY" in output, output
                pod = await owned_pod(kubernetes_config, instance.sandbox_id)
                assert pod["spec"]["serviceAccountName"] == account
                assert pod["spec"]["automountServiceAccountToken"] is False
                assert pod["spec"]["nodeSelector"] == {"kubernetes.io/hostname": target}
                assert pod["spec"]["nodeName"] == target
                assert await handle.cancel(CancellationRequest()) is not None
        finally:
            await kubectl(kubernetes_config, "delete", "serviceaccount", account, "--wait=true")
        assert await owned_pods(kubernetes_config) == pods

    asyncio.run(check())


def test_real_unsatisfiable_node_selector_fails_closed(
    kubernetes_config: KubernetesConfig,
) -> None:
    kubeconfig, context, namespace, image, executable = kubernetes_config
    pinned = KubernetesBackend(
        KubernetesBackendConfiguration(
            kubeconfig=kubeconfig,
            context=context,
            namespace=namespace,
            image=image,
            executable=executable,
            command_timeout=30,
            startup_timeout=10,
            node_selector={"isolattice.io/no-such-pool": "absent"},
        )
    )

    async def check() -> None:
        pods = await owned_pods(kubernetes_config)
        async with (
            Sandbox(SandboxConfiguration(backend=pinned)) as sandbox,
            await sandbox.create(SandboxCreateRequest(policy=policy())) as instance,
        ):
            with pytest.raises(SandboxError):
                await instance.run(ExecutionRequest(("/bin/true",)))
        assert await owned_pods(kubernetes_config) == pods

    asyncio.run(check())


def test_real_missing_service_account_is_rejected(kubernetes_config: KubernetesConfig) -> None:
    kubeconfig, context, namespace, image, executable = kubernetes_config
    missing = KubernetesBackend(
        KubernetesBackendConfiguration(
            kubeconfig=kubeconfig,
            context=context,
            namespace=namespace,
            image=image,
            executable=executable,
            service_account=f"absent-{uuid.uuid4().hex[:8]}",
        )
    )

    async def check() -> None:
        async with Sandbox(SandboxConfiguration(backend=missing)) as sandbox:
            (report,) = await sandbox.discover()
            assert not report.available
            assert report.error is not None

    asyncio.run(check())


def test_real_reconcile_refuses_unrecorded_pods(
    kubernetes_config: KubernetesConfig, tmp_path: Path
) -> None:
    sandbox_id = uuid.uuid4().hex
    execution_id = uuid.uuid4().hex
    _, _, namespace, image, _ = kubernetes_config

    def orphan(name: str, execution: str) -> bytes:
        return json.dumps(
            {
                "apiVersion": "v1",
                "kind": "Pod",
                "metadata": {
                    "name": name,
                    "namespace": namespace,
                    "labels": {
                        kubernetes._OWNER_LABEL: sandbox_id,
                        kubernetes._EXECUTION_LABEL: execution,
                    },
                },
                "spec": {
                    "restartPolicy": "Never",
                    "automountServiceAccountToken": False,
                    "terminationGracePeriodSeconds": 1,
                    "securityContext": {
                        "runAsNonRoot": True,
                        "runAsUser": 65534,
                        "seccompProfile": {"type": "RuntimeDefault"},
                    },
                    "containers": [
                        {
                            "name": "workload",
                            "image": image,
                            "imagePullPolicy": "Never",
                            "command": ["/bin/sleep", "600"],
                            "securityContext": {
                                "allowPrivilegeEscalation": False,
                                "capabilities": {"drop": ["ALL"]},
                            },
                        }
                    ],
                },
            }
        ).encode()

    impostor = f"impostor-{uuid.uuid4().hex[:8]}"

    async def check() -> None:
        backend = backend_for(kubernetes_config)
        path = tmp_path / "pod-recovery.sqlite3"
        journal = journal_for(path)
        await journal.open()
        try:
            session = await prepare_journaled(backend, journal, sandbox_id, policy())
            await create_journaled_boundary(session, journal, sandbox_id, execution_id)
            await journal.close()
            journal = journal_for(path)
            await journal.open()
            recovery = await journal.recovery(sandbox_id)
            assert recovery is not None
            await kubectl(
                kubernetes_config,
                "create",
                "--filename=-",
                stdin=orphan(impostor, uuid.uuid4().hex),
            )
            with pytest.raises(TerminationVerificationError, match="unrecorded"):
                await backend.reconcile_recoverable(
                    RecoverableReconciliationRequest(sandbox_id, fast_termination(), recovery)
                )
            remaining = json.loads(
                await kubectl(
                    kubernetes_config,
                    "get",
                    "pods",
                    f"--selector={kubernetes._OWNER_LABEL}={sandbox_id}",
                    "-o",
                    "json",
                )
            )["items"]
            assert {pod["metadata"]["name"] for pod in remaining} == {
                impostor,
                f"isolattice-{execution_id}",
            }
            await kubectl(kubernetes_config, "delete", "pod", impostor, "--wait=true")
            reports = await backend.reconcile_recoverable(
                RecoverableReconciliationRequest(sandbox_id, fast_termination(), recovery)
            )
            assert [report.state for report in reports] == ["terminated"]
        finally:
            await journal.close()
            await kubectl(
                kubernetes_config,
                "delete",
                "pod",
                impostor,
                f"isolattice-{execution_id}",
                "--ignore-not-found",
                "--grace-period=1",
                "--wait=true",
            )

    asyncio.run(check())


def test_real_least_privilege_operator_runs_and_cleans_up(
    kubernetes_operator_config: KubernetesConfig,
) -> None:
    async def check() -> None:
        before = await owned_pods(kubernetes_operator_config)
        async with (
            Sandbox(
                SandboxConfiguration(backend=backend_for(kubernetes_operator_config))
            ) as sandbox,
            await sandbox.create(SandboxCreateRequest(policy=policy())) as instance,
        ):
            result = await instance.run(ExecutionRequest(("/bin/echo", "operator")))
            assert result.exit_code == 0
            assert result.stdout == b"operator\n"
        assert await owned_pods(kubernetes_operator_config) == before

    asyncio.run(check())


async def owned_jobs_and_pods(config: KubernetesConfig) -> tuple[set[str], set[str]]:
    return await owned(config, "jobs"), await owned(config, "pods")


async def wait_released(config: KubernetesConfig, before: tuple[set[str], set[str]]) -> None:
    # Pods of a Foreground-deleted Job may disappear asynchronously after the Job.
    async with asyncio.timeout(60):
        while True:
            if await owned_jobs_and_pods(config) == before:
                return
            await asyncio.sleep(1)


def test_real_job_execution_attaches_one_pod_and_cleans_up(
    kubernetes_config: KubernetesConfig,
) -> None:
    async def check() -> None:
        before = await owned_jobs_and_pods(kubernetes_config)
        async with Sandbox(
            SandboxConfiguration(backend=backend_for(kubernetes_config, workload="job"))
        ) as sandbox:
            (report,) = await sandbox.discover()
            assert report.available, report.error
            assert "Job" in report.capabilities[Capability.VERIFIED_TERMINATION].detail
            async with await sandbox.create(SandboxCreateRequest(policy=policy())) as instance:
                result = await instance.run(
                    ExecutionRequest(
                        (
                            "/bin/sh",
                            "-c",
                            'IFS= read -r l; echo "job:$l:$(id -u)"; hostname; exit 3',
                        ),
                        stdin=b"input\n",
                    )
                )
        assert result.exit_code == 3
        output, hostname = result.stdout.decode().splitlines()
        assert output == "job:input:65534"
        # The Job controller names its Pod after the Job plus a generated suffix.
        assert re.fullmatch(r"isolattice-[0-9a-f]{32}-[a-z0-9]{5}", hostname), hostname
        await wait_released(kubernetes_config, before)

    asyncio.run(check())


def test_real_job_timeout_and_network_policy_release(
    kubernetes_config: KubernetesConfig,
) -> None:
    async def check() -> None:
        before = await owned_jobs_and_pods(kubernetes_config)
        policies = await owned(kubernetes_config, "networkpolicies")
        backend = network_backend(kubernetes_config, workload="job")
        async with Sandbox(SandboxConfiguration(backend=backend)) as sandbox:
            async with await sandbox.create(
                SandboxCreateRequest(policy=policy(network=NetworkAccess.NONE))
            ) as instance:
                result = await instance.run(ExecutionRequest(("/bin/sh", "-c", NETWORK_PROBE)))
                assert result.stdout.decode().split() == ["denied"] * 4
            async with await sandbox.create(
                SandboxCreateRequest(policy=policy(execution_timeout=3))
            ) as instance:
                with pytest.raises(SandboxTimeoutError):
                    await instance.run(ExecutionRequest(("/bin/sleep", "600")))
        await wait_released(kubernetes_config, before)
        await wait_policies_released(kubernetes_config, policies)

    asyncio.run(check())


def test_real_reconcile_removes_orphaned_jobs_and_their_pods(
    kubernetes_config: KubernetesConfig, tmp_path: Path
) -> None:
    sandbox_id = uuid.uuid4().hex
    execution_id = uuid.uuid4().hex

    async def check() -> None:
        before = await owned_jobs_and_pods(kubernetes_config)
        backend = backend_for(kubernetes_config, workload="job")
        path = tmp_path / "job-recovery.sqlite3"
        journal = journal_for(path)
        await journal.open()
        try:
            session = await prepare_journaled(backend, journal, sandbox_id, policy())
            await create_journaled_boundary(session, journal, sandbox_id, execution_id)
            await journal.close()
            journal = journal_for(path)
            await journal.open()
            recovery = await journal.recovery(sandbox_id)
            assert recovery is not None
            reports = await backend.reconcile_recoverable(
                RecoverableReconciliationRequest(sandbox_id, fast_termination(), recovery)
            )
            assert [report.state for report in reports] == ["terminated"]
            await wait_released(kubernetes_config, before)
        finally:
            await journal.close()
            await kubectl(
                kubernetes_config,
                "delete",
                "job",
                f"isolattice-{execution_id}",
                "--ignore-not-found",
                "--cascade=foreground",
                "--wait=true",
            )

    asyncio.run(check())


def test_real_least_privilege_operator_runs_jobs(
    kubernetes_operator_config: KubernetesConfig,
) -> None:
    async def check() -> None:
        before = await owned_jobs_and_pods(kubernetes_operator_config)
        backend = backend_for(kubernetes_operator_config, workload="job")
        async with (
            Sandbox(SandboxConfiguration(backend=backend)) as sandbox,
            await sandbox.create(SandboxCreateRequest(policy=policy())) as instance,
        ):
            result = await instance.run(ExecutionRequest(("/bin/echo", "operator-job")))
            assert result.stdout == b"operator-job\n"
        await wait_released(kubernetes_operator_config, before)

    asyncio.run(check())


WORKSPACE_SCRIPT = (
    'if [ -f /workspace/note ]; then cat /workspace/note; else echo "$(id -u):$(hostname)" '
    '> /workspace/note && echo written; fi; stat -c "%u:%g:%a" /workspace/note'
)


async def run_workspace_twice(backend: KubernetesBackend, config: KubernetesConfig) -> str:
    """Write from one Pod and read from another; return the instance's sandbox ID."""
    async with (
        Sandbox(SandboxConfiguration(backend=backend)) as sandbox,
        await sandbox.create(
            SandboxCreateRequest(
                policy=policy(workspace=True, required_capabilities=(Capability.WORKSPACE,))
            )
        ) as instance,
    ):
        assert instance.workspace_path == "/workspace"
        claim = f"isolattice-{instance.sandbox_id}-workspace"
        listing = json.loads(await kubectl(config, "get", "pvc", claim, "--output=json"))
        assert listing["metadata"]["labels"][kubernetes._OWNER_LABEL] == instance.sandbox_id
        assert listing["spec"]["accessModes"] == ["ReadWriteOnce"]
        first = await instance.run(ExecutionRequest(("/bin/sh", "-c", WORKSPACE_SCRIPT)))
        second = await instance.run(ExecutionRequest(("/bin/sh", "-c", WORKSPACE_SCRIPT)))
        assert first.exit_code == second.exit_code == 0, (first.stderr, second.stderr)
        written, owner = first.stdout.decode().split()
        note, owner_again = second.stdout.decode().split()
        assert written == "written"
        assert owner == owner_again
        assert owner.startswith("65534:")
        uid, writer = note.split(":")
        assert uid == "65534"
        # Each execution is a separate Pod; only the claim carried the file across.
        assert writer.startswith(f"isolattice-{first.execution_id}")
        return instance.sandbox_id


@pytest.mark.parametrize("workload", ["pod", "job"])
def test_real_workspace_claim_persists_across_pods_and_is_released(
    kubernetes_config: KubernetesConfig, workload: str
) -> None:
    async def check() -> None:
        before = await owned(kubernetes_config, "persistentvolumeclaims")
        workloads = await owned_jobs_and_pods(kubernetes_config)
        backend = backend_for(kubernetes_config, workload=workload, workspace_bytes=64 * 2**20)
        report = await backend.discover()
        assert report.capabilities[Capability.WORKSPACE].state is CapabilityState.SUPPORTED
        await run_workspace_twice(backend, kubernetes_config)
        # Close deletes the claim by UID and waits until the API server stops reporting it.
        assert await owned(kubernetes_config, "persistentvolumeclaims") == before
        await wait_released(kubernetes_config, workloads)

    asyncio.run(check())


def test_real_workspace_requires_configuration(kubernetes_config: KubernetesConfig) -> None:
    async def check() -> None:
        async with Sandbox(SandboxConfiguration(backend=backend_for(kubernetes_config))) as sandbox:
            with pytest.raises(SandboxCapabilityError, match="workspace_bytes"):
                await sandbox.create(SandboxCreateRequest(policy=policy(workspace=True)))

    asyncio.run(check())


def test_real_orphaned_workspace_claim_is_reconciled(
    kubernetes_config: KubernetesConfig, tmp_path: Path
) -> None:
    async def check() -> None:
        backend = backend_for(kubernetes_config, workspace_bytes=64 * 2**20)
        sandbox_id = uuid.uuid4().hex
        claim = f"isolattice-{sandbox_id}-workspace"
        path = tmp_path / "pvc-recovery.sqlite3"
        journal = journal_for(path)
        await journal.open()
        session: BackendSession | None = None
        try:
            session = await prepare_journaled(backend, journal, sandbox_id, policy(workspace=True))
            await journal.close()
            journal = journal_for(path)
            await journal.open()
            recovery = await journal.recovery(sandbox_id)
            assert recovery is not None
            pvc = [resource for resource in recovery.resources if resource.kind == "pvc"]
            assert len(pvc) == 1
            assert pvc[0].name == claim
            assert pvc[0].identifier
            assert (
                await backend.reconcile_recoverable(
                    RecoverableReconciliationRequest(sandbox_id, fast_termination(), recovery)
                )
                == ()
            )
            stdout = await kubectl(
                kubernetes_config, "get", "pvc", claim, "--ignore-not-found", "--output=name"
            )
            assert stdout == b""
        finally:
            await journal.close()
            if session is not None:
                await session.close()

    asyncio.run(check())


def test_real_least_privilege_operator_uses_a_workspace(
    kubernetes_operator_config: KubernetesConfig,
) -> None:
    async def check() -> None:
        before = await owned(kubernetes_operator_config, "persistentvolumeclaims")
        backend = backend_for(kubernetes_operator_config, workspace_bytes=64 * 2**20)
        await run_workspace_twice(backend, kubernetes_operator_config)
        assert await owned(kubernetes_operator_config, "persistentvolumeclaims") == before

    asyncio.run(check())


EXAMPLE_CASES = [
    (
        "10-kubernetes",
        "kubernetes_isolated_run.py",
        (
            "Backend: kubernetes",
            "Kubernetes API v",
            "Unverifiable network isolation: rejected",
            "uid=65534",
            "caps=0000000000000000",
            "memory.max=67108864",
            "cpu.max=25000 100000",
            "root=read-only",
            "scratch=full",
            "token=none",
            "stdin=from the host",
            "greeting=hello",
            "Owned Pod released: True",
        ),
    ),
    (
        "10-kubernetes",
        "kubernetes_network_policy.py",
        (
            "Backend: kubernetes",
            "Allowlist: supported",
            "network=none: denied, denied, denied, denied",
            "network=allowlist: open, denied, denied, denied",
            "Owned Pods released: True",
        ),
    ),
    (
        "10-kubernetes",
        "kubernetes_job.py",
        (
            "Backend: kubernetes",
            "Workload: one batch/v1 Job per execution, backoffLimit 0",
            "uid=65534",
            "Pod created by the Job controller: True",
            "Owned Job released: True",
            "Owned Jobs and Pods remaining: 0",
        ),
    ),
    (
        "10-kubernetes",
        "kubernetes_workspace.py",
        (
            "Backend: kubernetes",
            "Workspace: supported",
            "Workspace path: /workspace",
            "uid=65534",
            "Second Pod read the first Pod's file: True",
            "Owned claim released on close: True",
        ),
    ),
]


def test_every_kubernetes_example_has_a_live_test_case() -> None:
    root = Path(__file__).resolve().parents[2] / "examples"
    expected = {root / directory / filename for directory, filename, _ in EXAMPLE_CASES}
    assert set(root.rglob("kubernetes_*.py")) == expected


@pytest.mark.parametrize(("directory", "filename", "expected"), EXAMPLE_CASES)
def test_runnable_kubernetes_examples(
    kubernetes_config: KubernetesConfig, directory: str, filename: str, expected: tuple[str, ...]
) -> None:
    kubeconfig, context, namespace, image, executable = kubernetes_config
    root = Path(__file__).resolve().parents[2]
    interpreter = str(Path(sys.base_prefix) / "python.exe") if os.name == "nt" else sys.executable
    environment = dict(os.environ, PYTHONPATH=str(root / "src"))

    async def run() -> tuple[int, bytes, bytes]:
        before = await owned_pods(kubernetes_config)
        process = await asyncio.create_subprocess_exec(
            interpreter,
            str(root / "examples" / directory / filename),
            f"--kubeconfig={kubeconfig}",
            f"--context={context}",
            f"--namespace={namespace}",
            f"--image={image}",
            *((f"--executable={executable}",) if executable else ()),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=environment,
        )
        async with asyncio.timeout(300):
            stdout, stderr = await process.communicate()
        assert process.returncode is not None
        assert await owned_pods(kubernetes_config) == before
        return process.returncode, stdout, stderr

    code, stdout, stderr = asyncio.run(run())
    assert code == 0, (stdout, stderr)
    assert stderr == b"", stderr
    for text in expected:
        assert text in stdout.decode()
