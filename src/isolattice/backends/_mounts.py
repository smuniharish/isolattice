"""Host-side resolution of bind-mount sources shared by container backends."""

from __future__ import annotations

import asyncio
import ntpath
import os
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from ..errors import SandboxCapabilityError

if TYPE_CHECKING:
    from ..models import BindMount

_FORBIDDEN = frozenset('\0\n\r,"')


@dataclass(frozen=True, slots=True)
class ResolvedMount:
    """A bind mount whose source was resolved on the client host."""

    mount: BindMount
    host_path: str
    engine_path: str

    def options(self) -> tuple[str, ...]:
        """Return the mount options the engine must apply."""
        flags = ["ro" if self.mount.read_only else "rw", "nosuid", "nodev"]
        if not self.mount.executable:
            flags.append("noexec")
        return tuple(flags)


def machine_path(path: str) -> str:
    """Translate a Windows host path to the Podman machine's ``/mnt/<drive>`` path."""
    drive, rest = ntpath.splitdrive(path)
    if len(drive) != 2 or drive[1] != ":" or not drive[0].isalpha():
        raise SandboxCapabilityError("bind mounts need a local drive-letter path on Windows")
    return f"/mnt/{drive[0].lower()}{rest.replace(chr(92), '/')}"


def _resolve(mount: BindMount, *, windows: bool) -> ResolvedMount:
    try:
        resolved = Path(mount.source).resolve(strict=True)
        status = resolved.stat()
    except OSError as error:
        raise SandboxCapabilityError(
            f"bind mount source for {mount.target} does not exist or is not accessible"
        ) from error
    if not (stat.S_ISDIR(status.st_mode) or stat.S_ISREG(status.st_mode)):
        raise SandboxCapabilityError(
            f"bind mount source for {mount.target} must be a directory or regular file, "
            "not a socket, device or pipe"
        )
    real = str(resolved)
    if resolved.parent == resolved:
        raise SandboxCapabilityError("a filesystem root cannot be bind mounted")
    if _FORBIDDEN & set(real):
        raise SandboxCapabilityError(
            f"the resolved bind mount source for {mount.target} contains unsafe characters"
        )
    if windows:
        if real.startswith("\\\\"):
            raise SandboxCapabilityError("network and device paths cannot be bind mounted")
        engine = machine_path(real)
    else:
        engine = real
    return ResolvedMount(mount, real, engine)


async def resolve_mounts(mounts: tuple[BindMount, ...]) -> tuple[ResolvedMount, ...]:
    """Resolve every mount source off the event loop.

    Symbolic links are resolved once here and the engine receives the resolved
    path. A source replaced after resolution is still subject to the engine's own
    path handling; callers own the integrity of the directories they mount.

    Raises:
        SandboxCapabilityError: If a source is missing, is not a directory or regular
            file, is a filesystem root or resolves to an unsafe path.
    """
    if not mounts:
        return ()
    windows = os.name == "nt"
    return await asyncio.to_thread(
        lambda: tuple(_resolve(mount, windows=windows) for mount in mounts)
    )
