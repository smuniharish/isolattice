"""Run an untrusted-style workload under the native macOS Seatbelt backend.

Requires macOS. The trusted launcher applies a deny-default Seatbelt profile
with ``sandbox_init`` and the backend re-verifies each denial during discovery::

    python3 examples/08-native-backends/macos_seatbelt.py

Workloads run as the calling user and share the host kernel; kernel exploits are
outside its threat model.
"""

import asyncio
import os
import sys
import tempfile
from pathlib import Path

from isolattice import (
    Capability,
    ExecutionRequest,
    LocalArtifactStore,
    LocalArtifactStoreConfiguration,
    MacOSSeatbeltBackend,
    MacOSSeatbeltBackendConfiguration,
    Sandbox,
    SandboxCapabilityError,
    SandboxConfiguration,
    SandboxCreateRequest,
    SandboxPolicy,
    SandboxTimeoutError,
    SnapshotRequest,
)
from isolattice.backends.macos import DEFAULT_READ_ONLY_PATHS

# The workload interpreter's installation must be readable and executable.
_PREFIX = os.path.realpath(sys.base_prefix)
_PYTHON = os.path.realpath(getattr(sys, "_base_executable", sys.executable))

_PROBE = """
import os, socket, sys
def denied(operation):
    try:
        operation()
    except PermissionError:
        return True
    return False
def connect():
    with socket.create_connection(("1.1.1.1", 53), 2):
        pass
print("home denied" if denied(lambda: os.listdir(sys.argv[1])) else "home visible")
print("write denied" if denied(lambda: open(sys.argv[2], "x").close()) else "write allowed")
print("network blocked" if denied(connect) else "network reachable")
print("fork denied" if denied(os.fork) else "fork allowed")
"""


async def main(home: str) -> None:
    backend = MacOSSeatbeltBackend(
        MacOSSeatbeltBackendConfiguration(read_only_paths=(*DEFAULT_READ_ONLY_PATHS, _PREFIX))
    )
    report = await backend.discover()
    print(f"Backend: {report.name} (available: {report.available})")
    if not report.available:
        raise RuntimeError(f"the Seatbelt backend is unavailable: {report.error}")

    policy = SandboxPolicy(
        workspace=True,
        execution_timeout=30,
        required_capabilities=(
            Capability.FILESYSTEM_ISOLATION,
            Capability.NETWORK_ISOLATION,
            Capability.VERIFIED_TERMINATION,
            Capability.PROCESS_LIMIT,
            Capability.SNAPSHOTS,
        ),
    )
    with tempfile.TemporaryDirectory(prefix="isolattice-") as directory:
        outside = str(Path(directory, "outside"))
        store = LocalArtifactStore(LocalArtifactStoreConfiguration(tempfile.mkdtemp(dir=directory)))
        async with Sandbox(SandboxConfiguration(backend=backend, artifact_store=store)) as sandbox:
            key = "workspace.tar"
            async with await sandbox.create(SandboxCreateRequest(policy=policy)) as instance:
                probe = await instance.run(
                    ExecutionRequest(argv=(_PYTHON, "-I", "-S", "-c", _PROBE, home, outside))
                )
                lines = probe.stdout.decode().splitlines()
                expected = ["home denied", "write denied", "network blocked", "fork denied"]
                if lines != expected or await asyncio.to_thread(Path(outside).exists):
                    raise RuntimeError(f"unexpected sandbox behaviour: {lines} {probe.stderr!r}")
                print("Filesystem: host home and outside writes denied")
                print("Network: blocked")
                print("Processes: fork denied")

                try:
                    await instance.run(ExecutionRequest(argv=("/bin/sleep", "600"), timeout=1))
                except SandboxTimeoutError as error:
                    stopped = error.report
                else:
                    raise RuntimeError("the workload was expected to exceed its deadline")
                if stopped is None or not stopped.resources_released:
                    raise RuntimeError("termination was not verified")
                print(f"Timeout cleanup: {stopped.state}")

                # The workspace is the working directory for cwd /workspace.
                await instance.run(
                    ExecutionRequest(argv=("/bin/sh", "-c", "echo kept > result"), cwd="/workspace")
                )
                await instance.snapshot(SnapshotRequest(key))
            async with await sandbox.create(
                SandboxCreateRequest(policy=policy, workspace_snapshot=key)
            ) as restored:
                result = await restored.run(
                    ExecutionRequest(argv=("/bin/cat", "result"), cwd="/workspace")
                )
                if result.stdout != b"kept\n":
                    raise RuntimeError("the workspace snapshot was not restored")
                print("Workspace snapshot: restored into a new instance")

            try:
                await sandbox.create(
                    SandboxCreateRequest(
                        policy=SandboxPolicy(required_capabilities=(Capability.MEMORY_LIMIT,))
                    )
                )
            except SandboxCapabilityError:
                print("Required memory limit: rejected")
            else:
                raise RuntimeError("an unsupported capability was accepted")


if __name__ == "__main__":
    if sys.platform != "darwin":
        raise SystemExit("this example requires macOS")
    asyncio.run(main(str(Path.home())))
