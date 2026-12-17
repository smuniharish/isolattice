"""Stop owned sandboxes cleanly when the parent application receives Ctrl+C.

``shutdown_on_signals`` turns Ctrl+C (``SIGINT``) or Ctrl+Break (``SIGBREAK``) into
cancellation of the block, so the sandbox owners inside it stop, verify and release
every execution before the script exits. The script starts a process tree in a
Windows Job Object, prints its PIDs, and waits until you press Ctrl+C.

Job Objects are not a security boundary: the workload keeps this user's
filesystem, registry and network access. Run only trusted code.
"""

import argparse
import asyncio
import sys
import tempfile
from pathlib import Path

from isolattice import (
    ExecutionRequest,
    NetworkAccess,
    Sandbox,
    SandboxConfiguration,
    SandboxCreateRequest,
    SandboxPolicy,
    WindowsJobBackend,
    WindowsJobBackendConfiguration,
    shutdown_on_signals,
)

_SPAWN_TREE = """
import os, subprocess, sys, time
child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)"])
print(os.getpid(), child.pid, flush=True)
time.sleep(600)
"""


def _process_exited(pid: int) -> bool:
    if sys.platform == "win32":
        import ctypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.restype = ctypes.c_void_p
        handle = kernel32.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
        if not handle:
            return True
        try:
            return bool(kernel32.WaitForSingleObject(ctypes.c_void_p(handle), 0) == 0)
        finally:
            kernel32.CloseHandle(ctypes.c_void_p(handle))
    raise RuntimeError("this example requires Windows")


async def main(python: str, working_directory: Path) -> int:
    backend = WindowsJobBackend(WindowsJobBackendConfiguration(working_directory=working_directory))
    policy = SandboxPolicy(network=NetworkAccess.ENABLED, read_only_root=False)
    pids: list[int] = []
    async with (
        shutdown_on_signals() as shutdown,
        Sandbox(SandboxConfiguration(backend=backend)) as sandbox,
        await sandbox.create(SandboxCreateRequest(policy=policy)) as instance,
    ):
        handle = await instance.start(ExecutionRequest(argv=(python, "-c", _SPAWN_TREE)))
        output = handle.output()
        line = b""
        try:
            async for chunk in output:
                if chunk.stream == "stdout":
                    line += chunk.data
                    if line.endswith(b"\n"):
                        break
        finally:
            await output.aclose()
        pids = [int(pid) for pid in line.split()]
        print(f"Workload tree running: {len(pids)} processes", flush=True)
        print("Press Ctrl+C or Ctrl+Break to shut down", flush=True)
        await handle.wait()
        raise RuntimeError("the workload ended before a shutdown signal")
    if shutdown.received is None:
        raise RuntimeError("the block ended without a shutdown signal")
    print(f"Shutdown signal: {shutdown.received.name}")
    if not pids or not all(_process_exited(pid) for pid in pids):
        raise RuntimeError("a workload process survived shutdown")
    print("Workload tree terminated: True")
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--python",
        default=str(Path(sys.base_prefix) / "python.exe"),
        help="Absolute path of a Python interpreter (not a venv redirector) for the workload",
    )
    arguments = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="isolattice-") as directory:
        sys.exit(asyncio.run(main(arguments.python, Path(directory))))
