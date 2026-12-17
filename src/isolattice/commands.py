"""Extension point for starting trusted container-engine client processes.

Container backends (Podman, Docker, Kubernetes) control their engines through
command-line clients. A :class:`CommandRunner` decides how those client processes
start, for example to add auditing, tracing or a wrapper that reaches a remote
engine host. Native backends start their workload launchers directly because the
started process is itself the containment identity.
"""

from __future__ import annotations

import asyncio
from abc import abstractmethod
from collections.abc import Sequence
from dataclasses import dataclass
from typing import ClassVar, override

from .contracts import ExtensionPoint

__all__ = ["CommandRequest", "CommandRunner", "SubprocessRunner"]

STREAM_LIMIT = 65536


@dataclass(frozen=True, slots=True)
class CommandRequest:
    """An engine client process to start without a shell.

    Attributes:
        argv: The client executable and its arguments; nonempty strings, normalized
            to a tuple.
        stdin: Whether the caller writes to the process's standard input.
    """

    argv: Sequence[str]
    stdin: bool = False

    def __post_init__(self) -> None:
        if isinstance(self.argv, (str, bytes)) or not isinstance(self.argv, Sequence):
            raise TypeError("argv must be a sequence of strings")
        argv = tuple(self.argv)
        if not all(isinstance(item, str) for item in argv):
            raise TypeError("argv must contain strings")
        if not argv or not argv[0]:
            raise ValueError("argv must name an executable")
        if any("\0" in item for item in argv):
            raise ValueError("argv must not contain NUL characters")
        if type(self.stdin) is not bool:
            raise TypeError("stdin must be a bool")
        object.__setattr__(self, "argv", argv)


class CommandRunner(ExtensionPoint):
    """Starts engine client processes for container backends.

    The returned process must have piped stdout and stderr and, when ``stdin`` is
    true, a piped stdin; otherwise stdin must be closed or empty. The backend owns
    the process: it bounds its output, enforces deadlines, and kills and reaps it.
    """

    contract_version: ClassVar[int] = 3

    @abstractmethod
    async def spawn(self, request: CommandRequest, /) -> asyncio.subprocess.Process:
        """Start ``request.argv`` without a shell.

        Returns:
            The started client process.

        Raises:
            OSError: The client could not be started.
        """


class SubprocessRunner(CommandRunner):
    """Start clients as direct child processes with :mod:`asyncio` pipes."""

    @override
    async def spawn(self, request: CommandRequest, /) -> asyncio.subprocess.Process:
        """Start ``request.argv`` as a direct child process without a shell."""
        if not isinstance(request, CommandRequest):
            raise TypeError("request must be a CommandRequest")
        return await asyncio.create_subprocess_exec(
            *request.argv,
            stdin=asyncio.subprocess.PIPE if request.stdin else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            limit=STREAM_LIMIT,
        )
