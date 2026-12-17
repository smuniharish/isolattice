"""Pause and resume a rootless Podman workload, then terminate it while paused.

The engine freezes the container's cgroup. While paused the workload produces no
output; after resuming it continues. Cancelling a paused execution resumes it and
then terminates the whole container with verified cleanup.
"""

from __future__ import annotations

import argparse
import asyncio

from isolattice import (
    CancellationRequest,
    EventKind,
    ExecutionRequest,
    PodmanBackend,
    PodmanBackendConfiguration,
    RecordingEventSink,
    RecordingEventSinkConfiguration,
    Sandbox,
    SandboxConfiguration,
    SandboxCreateRequest,
    SandboxPolicy,
)

LOOP = "i=0; while true; do i=$((i+1)); echo $i; sleep 0.1; done"


async def main(connection: str, image: str) -> None:
    """Pause a counting loop, verify it stops, resume it and cancel it while paused."""
    events = RecordingEventSink(RecordingEventSinkConfiguration(capacity=100))
    lines: list[bytes] = []
    progress = asyncio.Condition()
    async with (
        Sandbox(
            SandboxConfiguration(
                backend=PodmanBackend(
                    PodmanBackendConfiguration(connection=connection, image=image)
                ),
                event_sink=events,
            )
        ) as sandbox,
        await sandbox.create(
            SandboxCreateRequest(policy=SandboxPolicy(execution_timeout=120))
        ) as instance,
    ):
        handle = await instance.start(ExecutionRequest(argv=("/bin/sh", "-c", LOOP)))

        async def collect() -> None:
            async for chunk in handle.output():
                async with progress:
                    lines.extend(chunk.data.splitlines())
                    progress.notify_all()

        reader = asyncio.create_task(collect())
        try:
            async with asyncio.timeout(60), progress:
                await progress.wait_for(lambda: len(lines) >= 5)
            await handle.pause()
            await asyncio.sleep(0.5)
            frozen_at = len(lines)
            await asyncio.sleep(1.5)
            print(f"Paused: {handle.paused}")
            print(f"Output while paused: {len(lines) - frozen_at} lines")
            if len(lines) != frozen_at:
                raise RuntimeError("the workload produced output while paused")
            await handle.resume()
            async with asyncio.timeout(30), progress:
                await progress.wait_for(lambda: len(lines) >= frozen_at + 5)
            print(f"Resumed and progressing: {len(lines) > frozen_at}")
            await handle.pause()
            report = await handle.cancel(CancellationRequest())
        finally:
            reader.cancel()
            await asyncio.gather(reader, return_exceptions=True)
        if report is None or report.state != "terminated" or not report.resources_released:
            raise RuntimeError(f"termination of the paused container was not verified: {report}")
        print(f"Terminated while paused: {report.state}")
        print(f"Owned container released: {report.resources_released}")
    kinds = {event.kind for event in events.events}
    print(f"Pause events recorded: {EventKind.EXECUTION_PAUSED in kinds}")
    print(f"Resume events recorded: {EventKind.EXECUTION_RESUMED in kinds}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--connection", required=True, help="rootless Podman connection name")
    parser.add_argument("--image", required=True, help="local image containing /bin/sh")
    arguments = parser.parse_args()
    asyncio.run(main(arguments.connection, arguments.image))
