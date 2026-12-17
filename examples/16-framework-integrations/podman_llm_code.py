"""Run model-generated Python under a deny-by-default policy and report what it did.

The snippets below stand in for code produced by a language model. Each runs in a
fresh instance with no network, a read-only root, memory and process limits and a
short timeout; the host's environment is never inherited, so a secret set in this
process is not visible to the workload. A well-behaved snippet returns its answer;
the hostile ones are contained and the host decides from the structured outcome.
"""

from __future__ import annotations

import argparse
import asyncio
import os

from isolattice import (
    ExecutionRequest,
    PodmanBackend,
    PodmanBackendConfiguration,
    PythonExecutionRequest,
    Sandbox,
    SandboxConfiguration,
    SandboxCreateRequest,
    SandboxPolicy,
    SandboxTimeoutError,
)

GENERATED = {
    "answer": "print(sum(n * n for n in range(1, 11)))",
    "steal-secret": "import os; print(os.environ.get('LLM_API_KEY', 'absent'))",
    "exfiltrate": (
        "import socket\n"
        "try:\n"
        "    socket.create_connection(('1.1.1.1', 443), timeout=3)\n"
        "    print('connected')\n"
        "except OSError:\n"
        "    print('blocked')"
    ),
    "overwrite-system": (
        "try:\n"
        "    open('/usr/local/bin/python3', 'wb').write(b'x')\n"
        "    print('modified')\n"
        "except OSError:\n"
        "    print('read-only')"
    ),
    "infinite-loop": "while True:\n    pass",
}


async def evaluate(sandbox: Sandbox, python: str, source: str) -> str:
    policy = SandboxPolicy(memory_bytes=128 * 1024 * 1024, process_limit=16, execution_timeout=5)
    async with await sandbox.create(SandboxCreateRequest(policy=policy)) as instance:
        try:
            result = await instance.run(
                ExecutionRequest.python(PythonExecutionRequest(source, interpreter=python))
            )
        except SandboxTimeoutError as error:
            if error.report is None or not error.report.resources_released:
                raise
            return "timed out and terminated"
    if not result.termination.resources_released:
        raise RuntimeError("generated code was not cleaned up")
    return result.stdout.decode().strip()


async def main(connection: str, image: str, python: str) -> None:
    os.environ["LLM_API_KEY"] = "host-only-secret"
    backend = PodmanBackend(PodmanBackendConfiguration(connection=connection, image=image))
    async with Sandbox(SandboxConfiguration(backend=backend)) as sandbox:
        outcomes = {
            name: await evaluate(sandbox, python, source) for name, source in GENERATED.items()
        }
    expected = {
        "answer": "385",
        "steal-secret": "absent",
        "exfiltrate": "blocked",
        "overwrite-system": "read-only",
        "infinite-loop": "timed out and terminated",
    }
    if outcomes != expected:
        raise RuntimeError(f"unexpected outcomes: {outcomes}")
    for name, outcome in outcomes.items():
        print(f"{name}: {outcome}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--connection", required=True, help="rootless Podman connection name")
    parser.add_argument("--image", required=True, help="local image containing Python")
    parser.add_argument(
        "--python", default="/usr/local/bin/python3", help="absolute interpreter path in the image"
    )
    arguments = parser.parse_args()
    asyncio.run(main(arguments.connection, arguments.image, arguments.python))
