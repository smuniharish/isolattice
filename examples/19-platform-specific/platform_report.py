"""Report what each native backend proves on this host, without assuming from the OS name.

Every native backend that can be configured on the current platform is probed with
``discover()``. The report prints each backend's own evidence: availability, the
probe error when unavailable, every capability state and the stated limitations.
``--require NAME`` exits with an error unless that backend reports itself available,
so a deployment can gate on evidence rather than on ``sys.platform``.
"""

import argparse
import asyncio
import os
import sys
import tempfile
from collections import Counter
from pathlib import Path

from isolattice import (
    Backend,
    BackendReport,
    CapabilityState,
    LinuxNamespaceBackendConfiguration,
    WindowsJobBackendConfiguration,
)


def native_backends(working_directory: Path, cgroup_root: str | None) -> dict[str, Backend | str]:
    """Return the native backends to probe, or why one cannot be configured here."""
    if sys.platform == "win32":
        from isolattice import WindowsAppContainerBackend, WindowsJobBackend

        return {
            "windows-job": WindowsJobBackend(
                WindowsJobBackendConfiguration(working_directory=working_directory)
            ),
            "windows-appcontainer": WindowsAppContainerBackend(),
        }
    if sys.platform == "darwin":
        from isolattice import MacOSSeatbeltBackend

        return {"macos-seatbelt": MacOSSeatbeltBackend()}
    if sys.platform == "linux":
        if not cgroup_root:
            return {
                "linux-namespaces": "not configured: pass --cgroup-root or set "
                "ISOLATTICE_LINUX_CGROUP_ROOT to a delegated cgroup v2 directory"
            }
        from isolattice import LinuxNamespaceBackend

        return {
            "linux-namespaces": LinuxNamespaceBackend(
                LinuxNamespaceBackendConfiguration(cgroup_root=cgroup_root)
            )
        }
    return {}


def show(report: BackendReport) -> None:
    states = Counter(evidence.state for evidence in report.capabilities.values())
    summary = ", ".join(f"{states[state]} {state.value}" for state in CapabilityState)
    print(f"{report.name}: available={report.available} ({summary})")
    if report.error:
        print(f"  probe error: {report.error}")
    for capability, evidence in sorted(report.capabilities.items(), key=lambda item: item[0].value):
        print(f"  {capability.value}: {evidence.state.value} - {evidence.detail}")
    for limitation in report.limitations:
        print(f"  limitation: {limitation}")


async def main(working_directory: Path, cgroup_root: str | None, required: list[str]) -> int:
    print(f"Platform: {sys.platform}")
    backends = native_backends(working_directory, cgroup_root)
    if not backends:
        print("No native backend exists for this platform; use a container or remote backend.")
    available: set[str] = set()
    for name, backend in backends.items():
        if isinstance(backend, str):
            print(f"{name}: {backend}")
            continue
        report = await backend.discover()
        show(report)
        if report.available:
            available.add(report.name)
    missing = [name for name in required if name not in available]
    for name in missing:
        print(f"required backend unavailable: {name}", file=sys.stderr)
    if required and not missing:
        print(f"Required backends available: {', '.join(required)}")
    return 1 if missing else 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--cgroup-root",
        default=os.environ.get("ISOLATTICE_LINUX_CGROUP_ROOT"),
        help="Delegated, process-free cgroup v2 directory for the Linux backend",
    )
    parser.add_argument(
        "--require",
        action="append",
        default=[],
        metavar="NAME",
        help="Fail unless this backend reports itself available (repeatable)",
    )
    arguments = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="isolattice-") as directory:
        status = asyncio.run(main(Path(directory), arguments.cgroup_root, arguments.require))
    raise SystemExit(status)
