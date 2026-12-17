"""Run a complete sandbox service: configuration, admission, quotas, audit and shutdown.

The service loads named policies from TOML, refuses any policy weaker than an
organization baseline, charges its instances to a tenant quota and serves a job
queue with workers on a bounded ``SandboxPool``. Every lifecycle event goes to a
hash-chained, HMAC-keyed audit log; job output is redacted before it leaves the
service. The service runs until a shutdown signal arrives (here it raises SIGINT
itself after the queue drains, as an operator or supervisor would), then the pool,
sandbox and audit log are closed in order and the audit log is verified.
"""

from __future__ import annotations

import argparse
import asyncio
import secrets
import signal
import tempfile
from pathlib import Path

from isolattice import (
    AuditLogConfiguration,
    AuditLogEventSink,
    AuditLogVerification,
    BaselinePolicyConfiguration,
    BaselinePolicyValidator,
    Capability,
    ExecutionRequest,
    NetworkAccess,
    PodmanBackend,
    PodmanBackendConfiguration,
    PolicyLookupRequest,
    QuotaConfiguration,
    QuotaResourceController,
    QuotaUsageRequest,
    Sandbox,
    SandboxCapabilityError,
    SandboxConfiguration,
    SandboxCreateRequest,
    SandboxPool,
    SandboxPoolConfiguration,
    SecretRedactor,
    SecretRedactorConfiguration,
    ShellExecutionRequest,
    TomlConfigurationProvider,
    TomlConfigurationProviderConfiguration,
    shutdown_on_signals,
    verify_audit_log,
)

POLICIES = """
[policies.jobs]
network = "none"
read_only_root = true
memory_bytes = 134217728
process_limit = 32
max_concurrent_executions = 1
required_capabilities = ["memory_limit"]
execution_timeout = 60

[policies.debug]
network = "enabled"
read_only_root = false
execution_timeout = 600
"""

JOBS = [("echo", "hello"), ("sum", "1 2 3 4"), ("leak", ""), ("echo", "bye")]
SCRIPTS = {
    "echo": 'echo "$1"',
    "sum": 'total=0; for n in $1; do total=$((total + n)); done; echo "$total"',
    "leak": 'echo "token=$SERVICE_TOKEN"',
}


async def serve(
    pool: SandboxPool, queue: asyncio.Queue[tuple[str, str]], token: str, results: list[str]
) -> None:
    redactor = SecretRedactor(SecretRedactorConfiguration([token]))

    async def worker() -> None:
        while True:
            name, argument = await queue.get()
            try:
                result = await pool.run(
                    ExecutionRequest.shell(
                        ShellExecutionRequest(
                            SCRIPTS[name],
                            args=(argument,),
                            interpreter="/bin/sh",
                            environment={"SERVICE_TOKEN": token},
                        )
                    )
                )
                if not result.termination.resources_released:
                    raise RuntimeError(f"job {name} was not released")
                results.append(redactor.redact_result(result).stdout.decode().strip())
            finally:
                queue.task_done()

    async def operator() -> None:
        await queue.join()
        signal.raise_signal(signal.SIGINT)

    async with asyncio.TaskGroup() as group:
        for _ in range(2):
            group.create_task(worker())
        group.create_task(operator())


async def main(connection: str, image: str, root: Path) -> None:
    (root / "policies.toml").write_text(POLICIES, encoding="utf-8")
    provider = TomlConfigurationProvider(
        TomlConfigurationProviderConfiguration(root / "policies.toml")
    )
    baseline = BaselinePolicyValidator(
        BaselinePolicyConfiguration(
            required_capabilities=(Capability.MEMORY_LIMIT,),
            allowed_network=(NetworkAccess.NONE,),
            max_execution_timeout=120,
            max_memory_bytes=256 * 1024 * 1024,
            require_read_only_root=True,
        )
    )
    quotas = QuotaResourceController(
        QuotaConfiguration(max_instances=2, max_memory_bytes=512 * 1024 * 1024)
    )
    key, token = secrets.token_bytes(32), secrets.token_hex(16)
    audit_path = root / "audit.jsonl"
    queue: asyncio.Queue[tuple[str, str]] = asyncio.Queue()
    for job in JOBS:
        queue.put_nowait(job)
    results: list[str] = []
    async with (
        AuditLogEventSink(AuditLogConfiguration(audit_path, key=key)) as audit,
        Sandbox(
            SandboxConfiguration(
                backend=PodmanBackend(
                    PodmanBackendConfiguration(connection=connection, image=image)
                ),
                event_sink=audit,
                policy_validators=(baseline,),
                resource_controller=quotas,
                tenant="service",
            )
        ) as sandbox,
    ):
        try:
            await sandbox.create(
                SandboxCreateRequest(policy=await provider.policy(PolicyLookupRequest("debug")))
            )
        except SandboxCapabilityError:
            print("Debug policy refused by baseline: True")
        else:
            raise RuntimeError("the baseline admitted a weak policy")
        async with SandboxPool(
            SandboxPoolConfiguration(
                sandbox, size=2, policy=await provider.policy(PolicyLookupRequest("jobs"))
            )
        ) as pool:
            print("Tenant instances in use:", quotas.usage(QuotaUsageRequest("service"))[0])
            async with shutdown_on_signals() as shutdown:
                await serve(pool, queue, token, results)
        print("Shutdown signal:", shutdown.received.name if shutdown.received else None)
        print("Tenant instances after shutdown:", quotas.usage(QuotaUsageRequest("service"))[0])
    print("Job outputs:", sorted(results))
    summary = await verify_audit_log(AuditLogVerification(audit_path, key=key))
    print("Audit log verified:", summary.records > 0)
    print("Token in audit log:", token in audit_path.read_text(encoding="utf-8"))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--connection", required=True, help="rootless Podman connection name")
    parser.add_argument("--image", required=True, help="local image containing /bin/sh")
    arguments = parser.parse_args()
    with tempfile.TemporaryDirectory() as directory:
        asyncio.run(main(arguments.connection, arguments.image, Path(directory)))
