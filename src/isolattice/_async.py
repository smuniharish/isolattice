"""Helpers for owned tasks whose cleanup must survive repeated cancellation."""

from __future__ import annotations

import asyncio
import contextlib
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, NoReturn

from .errors import SandboxBackendError, TerminationVerificationError

if TYPE_CHECKING:
    from collections.abc import Coroutine

_EXIT_POLL_INTERVAL = 0.1
_ATTACH_EXIT_GRACE = 2.0
_ATTACH_REAP_TIMEOUT = 5.0


def contains_uncertain_termination(error: BaseException) -> bool:
    """Return whether an exception tree contains an unverified termination."""
    if isinstance(error, TerminationVerificationError):
        return True
    if isinstance(error, BaseExceptionGroup):
        return any(contains_uncertain_termination(child) for child in error.exceptions)
    return False


async def root_exit(process: asyncio.subprocess.Process) -> int:
    """Return the exit code of ``process`` once it exits, even if its pipes stay open."""
    # Python 3.12 resolves wait() only after every pipe closes, so descendants holding
    # inherited pipes would hide the root's exit; returncode is set at exit everywhere.
    waiter = asyncio.ensure_future(process.wait())
    try:
        while True:
            done, _ = await asyncio.wait((waiter,), timeout=_EXIT_POLL_INTERVAL)
            if done:
                return waiter.result()
            if (code := process.returncode) is not None:
                return code
    finally:
        if not waiter.done():
            waiter.cancel()


async def reap_attach(process: asyncio.subprocess.Process) -> None:
    """Wait briefly for an attach client to exit, then kill and reap it."""
    if process.returncode is not None:
        return
    try:
        async with asyncio.timeout(_ATTACH_EXIT_GRACE):
            await process.wait()
        return
    except TimeoutError:
        with contextlib.suppress(ProcessLookupError):
            process.kill()
    try:
        async with asyncio.timeout(_ATTACH_REAP_TIMEOUT):
            await process.wait()
    except TimeoutError as error:
        raise SandboxBackendError("the owned backend attach client could not be reaped") from error


@dataclass(slots=True)
class Settled[T]:
    value: T | None
    error: BaseException | None
    interrupted: asyncio.CancelledError | None


async def discard_remaining(reader: asyncio.StreamReader) -> bool:
    discarded = False
    while await reader.read(65536):
        discarded = True
        await asyncio.sleep(0)
    return discarded


async def settle[T](task: asyncio.Task[T]) -> Settled[T]:
    interrupted: asyncio.CancelledError | None = None
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError as error:
            current = asyncio.current_task()
            if interrupted is None and current is not None and current.cancelling():
                interrupted = error
        except BaseException:
            break
    try:
        return Settled(task.result(), None, interrupted)
    except BaseException as error:
        return Settled(None, error, interrupted)


async def run_owned[T](operation: Coroutine[Any, Any, T]) -> T:
    """Wait for an owned operation to finish before propagating cancellation."""
    task = asyncio.create_task(operation)
    outcome = await settle(task)
    raise_combined("owned operation failed or was cancelled", outcome.error, outcome.interrupted)
    return task.result()


async def wait_until(task: asyncio.Task[object], deadline: float) -> asyncio.CancelledError | None:
    """Wait for ``task`` until a loop-time deadline without cancelling it.

    Caller cancellation is absorbed and returned so bounded cleanup still completes.
    """
    interrupted: asyncio.CancelledError | None = None
    loop = asyncio.get_running_loop()
    while not task.done():
        remaining = deadline - loop.time()
        if remaining <= 0:
            break
        try:
            await asyncio.wait((task,), timeout=remaining)
        except asyncio.CancelledError as error:
            if interrupted is None:
                interrupted = error
    return interrupted


def raise_combined(message: str, *errors: BaseException | None) -> None:
    present = [error for error in errors if error is not None]
    if len(present) == 1:
        raise present[0]
    if present:
        raise BaseExceptionGroup(message, present)


def raise_with_cleanup(
    message: str, failure: BaseException, *cleanup: BaseException | None
) -> NoReturn:
    """Raise ``failure``, grouped with any cleanup errors that also occurred."""
    present = [error for error in cleanup if error is not None]
    if present:
        raise BaseExceptionGroup(message, [failure, *present])
    raise failure
