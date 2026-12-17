"""Audit a rootless Podman sandbox, redact a secret from its output and report diagnostics.

The audit log is hash-chained JSON Lines keyed with an HMAC key; the workload
prints a token that the redactor removes from the streamed and captured output.
"""

from __future__ import annotations

import argparse
import asyncio
import secrets
import tempfile
from pathlib import Path

from isolattice import (
    AuditLogConfiguration,
    AuditLogEventSink,
    AuditLogVerification,
    ExecutionRequest,
    FanOutEventSink,
    FanOutEventSinkConfiguration,
    OutputRedactionRequest,
    PodmanBackend,
    PodmanBackendConfiguration,
    RecordingEventSink,
    RecordingEventSinkConfiguration,
    Sandbox,
    SandboxConfiguration,
    SandboxCreateRequest,
    SandboxPolicy,
    SecretRedactor,
    SecretRedactorConfiguration,
    verify_audit_log,
)


async def main(connection: str, image: str) -> None:
    """Run one audited execution and verify its audit log."""
    token = secrets.token_hex(16)
    key = secrets.token_bytes(32)
    redactor = SecretRedactor(SecretRedactorConfiguration([token]))
    recent = RecordingEventSink(RecordingEventSinkConfiguration(capacity=100))
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "audit.jsonl"
        async with (
            AuditLogEventSink(AuditLogConfiguration(path, key=key)) as audit,
            Sandbox(
                SandboxConfiguration(
                    backend=PodmanBackend(
                        PodmanBackendConfiguration(connection=connection, image=image)
                    ),
                    event_sink=FanOutEventSink(FanOutEventSinkConfiguration((audit, recent))),
                )
            ) as sandbox,
        ):
            async with await sandbox.create(
                SandboxCreateRequest(policy=SandboxPolicy())
            ) as instance:
                handle = await instance.start(
                    ExecutionRequest(
                        argv=("/bin/sh", "-c", 'printf "token=%s\\n" "$TOKEN"'),
                        environment={"TOKEN": token},
                    )
                )
                streamed = b"".join(
                    [
                        chunk.data
                        async for chunk in redactor.redact_output(
                            OutputRedactionRequest(handle.output())
                        )
                    ]
                )
                result = redactor.redact_result(await handle.wait())
                diagnostics = sandbox.diagnostics()
                print(f"Active instances: {len(diagnostics.instances)}")
            print(f"Streamed output: {streamed.decode().strip()}")
            print(f"Captured output: {result.stdout.decode().strip()}")
            print(f"Healthy after close: {sandbox.diagnostics().healthy}")
        summary = await verify_audit_log(AuditLogVerification(path, key=key))
        print(f"Verified audit records: {summary.records}")
        print(f"Recorded event kinds: {[event.kind.value for event in recent.events]}")
        print(f"Token in audit log: {token in path.read_text()}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--connection", required=True, help="rootless Podman connection name")
    parser.add_argument("--image", required=True, help="local image containing /bin/sh")
    arguments = parser.parse_args()
    asyncio.run(main(arguments.connection, arguments.image))
