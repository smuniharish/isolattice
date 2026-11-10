"""Shared support for the native, helper-launched backends."""

from __future__ import annotations

import asyncio
import contextlib
import os
import shutil
import sys
import tarfile
from pathlib import Path, PurePosixPath

from ..errors import SandboxBackendError, SandboxCapabilityError
from ..models import BackendReport, CapabilityState, SandboxPolicy

MAX_STATUS_BYTES = 4096


def require_supported(policy: SandboxPolicy, report: BackendReport) -> None:
    """Reject a policy that requires a capability the report does not support."""
    for capability in policy.required_capabilities:
        evidence = report.capabilities[capability]
        if evidence.state is not CapabilityState.SUPPORTED:
            raise SandboxCapabilityError(
                f"required capability {capability.value} is {evidence.state.value}: "
                f"{evidence.detail}"
            )


def resolve_interpreter(value: str | os.PathLike[str] | None) -> str:
    """Return the absolute POSIX interpreter that runs a trusted launcher."""
    if value is None:
        if not sys.executable:
            raise ValueError("helper_interpreter is required when sys.executable is unknown")
        return sys.executable
    if not isinstance(value, (str, os.PathLike)):
        raise TypeError("helper_interpreter must be a path")
    path = os.fspath(value)
    if not PurePosixPath(path).is_absolute() or "\0" in path:
        raise ValueError("helper_interpreter must be an absolute interpreter path")
    return path


async def read_status(descriptor: int, timeout: float) -> bytes:  # noqa: ASYNC109
    """Read a launcher status pipe until EOF, bounded in size and time; closes it."""
    loop = asyncio.get_running_loop()
    reader = asyncio.StreamReader(limit=MAX_STATUS_BYTES + 1)
    pipe = os.fdopen(descriptor, "rb", buffering=0)
    try:
        transport, _ = await loop.connect_read_pipe(
            lambda: asyncio.StreamReaderProtocol(reader), pipe
        )
    except BaseException:
        pipe.close()
        raise
    try:
        async with asyncio.timeout(timeout):
            data = bytearray()
            while chunk := await reader.read(MAX_STATUS_BYTES):
                data += chunk
                if len(data) > MAX_STATUS_BYTES:
                    break
            return bytes(data[:MAX_STATUS_BYTES])
    finally:
        transport.close()


async def reap(process: asyncio.subprocess.Process, launcher: str) -> None:
    """Kill and reap a launcher process that is not handed to the runtime."""
    if process.returncode is None:
        with contextlib.suppress(ProcessLookupError):
            process.kill()
    try:
        async with asyncio.timeout(5):
            await process.wait()
    except TimeoutError as error:
        raise SandboxBackendError(f"the {launcher} launcher could not be reaped") from error


def remove_tree(path: Path) -> None:
    """Remove a state tree whose workload may have removed owner permissions."""
    if not path.exists():
        return
    path.chmod(0o700)
    for current, directories, _ in path.walk():
        for name in directories:
            child = current / name
            if not child.is_symlink():
                child.chmod(0o700)
    shutil.rmtree(path)


def _anonymize(member: tarfile.TarInfo) -> tarfile.TarInfo:
    member.uid = member.gid = 0
    member.uname = member.gname = ""
    return member


async def export_tree(workspace: Path, destination: Path) -> None:
    """Write a host workspace directory to a new anonymized PAX tar archive."""

    def export() -> None:
        with tarfile.open(destination, mode="x:", format=tarfile.PAX_FORMAT) as bundle:
            for entry in sorted(workspace.iterdir()):
                bundle.add(entry, arcname=entry.name, filter=_anonymize)

    try:
        await asyncio.to_thread(export)
    except (OSError, tarfile.TarError) as error:
        raise SandboxBackendError(
            f"the workspace could not be exported: {type(error).__name__}"
        ) from error


async def import_tree(workspace: Path, source: Path) -> None:
    """Restore a tar archive into an empty host workspace with the data filter."""

    def restore() -> None:
        if any(workspace.iterdir()):
            raise SandboxBackendError("the workspace must be empty before a restore")
        with tarfile.open(source, mode="r:") as bundle:
            bundle.extractall(workspace, filter="data")

    try:
        await asyncio.to_thread(restore)
    except (OSError, tarfile.TarError) as error:
        raise SandboxBackendError(
            f"the workspace could not be restored: {type(error).__name__}"
        ) from error
