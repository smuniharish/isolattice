"""Parent-application shutdown: turn termination signals into owned cancellation.

``shutdown_on_signals`` cancels the task that entered it when the process receives
a termination signal. The cancellation unwinds every ``async with`` sandbox owner
inside the block, so each execution is stopped, verified and released by its
normal cleanup path, bounded by ``TerminationPolicy.cleanup_deadline``.

Signals cannot help when the parent is killed outright (``SIGKILL``, Windows
``TerminateProcess`` or a crash). Backends that need a guarantee for that case
bind the boundary to the parent instead, for example a kill-on-close Job Object or
``PR_SET_PDEATHSIG``; see the process-containment documentation.
"""

from __future__ import annotations

import asyncio
import signal
import sys
import threading
from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Self

if TYPE_CHECKING:
    from collections.abc import Callable
    from types import FrameType, TracebackType

__all__ = [
    "ShutdownSignals",
    "ShutdownSignalsConfiguration",
    "default_shutdown_signals",
    "shutdown_on_signals",
]

type _Handler = Callable[[int, FrameType | None], object] | int | None


def default_shutdown_signals() -> tuple[signal.Signals, ...]:
    """Signals that conventionally request a graceful shutdown on this platform.

    Windows delivers ``SIGINT`` for Ctrl+C and ``SIGBREAK`` for Ctrl+Break and
    console close; another process cannot send it a catchable ``SIGTERM``.
    """
    if sys.platform == "win32":
        return (signal.SIGINT, signal.SIGBREAK)
    else:
        return (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)


@dataclass(frozen=True, slots=True)
class ShutdownSignalsConfiguration:
    """The signals a :class:`ShutdownSignals` guard handles.

    Attributes:
        signals: Unique, catchable signals; ``None`` selects
            :func:`default_shutdown_signals`. Normalized to a tuple.

    Raises:
        TypeError: If ``signals`` is not a sequence of ``signal.Signals`` members.
        ValueError: If ``signals`` is empty, repeats a signal or names one that
            cannot be caught.
    """

    signals: Sequence[signal.Signals] | None = None

    def __post_init__(self) -> None:
        if self.signals is None:
            chosen = default_shutdown_signals()
        elif isinstance(self.signals, (str, bytes)) or not isinstance(self.signals, Sequence):
            raise TypeError("signals must be a sequence of signal.Signals members")
        else:
            chosen = tuple(self.signals)
        if not chosen:
            raise ValueError("at least one shutdown signal is required")
        if len(set(chosen)) != len(chosen):
            raise ValueError("shutdown signals must be unique")
        for number in chosen:
            if not isinstance(number, signal.Signals):
                raise TypeError("shutdown signals must be signal.Signals members")
            if number in {getattr(signal, "SIGKILL", None), getattr(signal, "SIGSTOP", None)}:
                raise ValueError(f"{number.name} cannot be caught")
        object.__setattr__(self, "signals", chosen)


class ShutdownSignals:
    """Async context manager that cancels its task when a shutdown signal arrives.

    The first signal cancels the task once. Later signals are recorded but do not
    cancel again, so the bounded cleanup that the first cancellation started is not
    interrupted. When the block ends because of that cancellation the
    ``CancelledError`` is absorbed, like ``asyncio.timeout`` absorbs its own, and
    ``received`` names the signal; any other exception, including cleanup failures,
    propagates unchanged. Previous handlers are restored on exit.

    Only the main thread of the main interpreter can install signal handlers, so
    entering from anywhere else raises ``RuntimeError`` instead of silently doing
    nothing.
    """

    def __init__(self, configuration: ShutdownSignalsConfiguration | None = None, /) -> None:
        if configuration is None:
            configuration = ShutdownSignalsConfiguration()
        if not isinstance(configuration, ShutdownSignalsConfiguration):
            raise TypeError("configuration must be a ShutdownSignalsConfiguration")
        self._signals = tuple(configuration.signals or ())
        self._received: list[signal.Signals] = []
        self._previous: dict[signal.Signals, _Handler] = {}
        self._task: asyncio.Task[object] | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._cancelling = 0
        self._cancelled = False

    @property
    def signals(self) -> tuple[signal.Signals, ...]:
        """Signals this guard handles."""
        return self._signals

    @property
    def received(self) -> signal.Signals | None:
        """The first shutdown signal received, or ``None``."""
        return self._received[0] if self._received else None

    @property
    def all_received(self) -> tuple[signal.Signals, ...]:
        """Every shutdown signal received while the guard was active, in order."""
        return tuple(self._received)

    async def __aenter__(self) -> Self:
        if self._task is not None:
            raise RuntimeError("a ShutdownSignals guard cannot be entered twice")
        if threading.current_thread() is not threading.main_thread():
            raise RuntimeError("shutdown signal handlers can only be installed by the main thread")
        task = asyncio.current_task()
        if task is None:
            raise RuntimeError("shutdown_on_signals must be entered inside a task")
        self._task = task
        self._loop = asyncio.get_running_loop()
        self._cancelling = task.cancelling()
        try:
            for number in self._signals:
                self._previous[number] = signal.signal(number, self._on_signal)
        except BaseException:
            self._restore()
            raise
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> bool:
        self._restore()
        task = self._task
        # Like asyncio.timeout: always undo our own cancel, absorb only its CancelledError.
        uncancelled = self._cancelled and task is not None and task.uncancel() <= self._cancelling
        return uncancelled and exc_type is asyncio.CancelledError

    def _restore(self) -> None:
        while self._previous:
            number, handler = self._previous.popitem()
            signal.signal(number, handler)

    def _on_signal(self, number: int, _frame: FrameType | None) -> None:
        loop = self._loop
        if loop is not None and not loop.is_closed():
            loop.call_soon_threadsafe(self._deliver, signal.Signals(number))

    def _deliver(self, number: signal.Signals) -> None:
        self._received.append(number)
        task = self._task
        if not self._cancelled and self._previous and task is not None and not task.done():
            self._cancelled = True
            task.cancel(f"shutdown requested by {number.name}")


def shutdown_on_signals(
    configuration: ShutdownSignalsConfiguration | None = None, /
) -> ShutdownSignals:
    """Cancel the current task on a shutdown signal so owned sandboxes clean up.

    Example::

        async def main() -> int:
            async with (
                shutdown_on_signals() as shutdown,
                Sandbox(SandboxConfiguration(backend=backend)) as sandbox,
            ):
                ...
            return 130 if shutdown.received else 0
    """
    return ShutdownSignals(configuration)
