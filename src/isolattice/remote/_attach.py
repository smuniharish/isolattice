"""Attach helper process that streams one remote execution's I/O.

The client runtime consumes this process like a local attach client: frames from the
server are written to stdout and stderr, and stdin is forwarded. It writes nothing of
its own; it exits 0 once the server reports the workload's exit, 4 when the server
reports a failure, and 3 when the connection is lost or the protocol is violated.
"""

from __future__ import annotations

import asyncio
import os
import ssl
import sys
import threading

import aiohttp

from ._wire import (
    ATTACH_CA_FILE,
    ATTACH_CERTIFICATE,
    ATTACH_EXITED,
    ATTACH_FAILED,
    ATTACH_KEY,
    ATTACH_LOST,
    ATTACH_STDIN,
    ATTACH_TICKET,
    ATTACH_URL,
    CHANNEL_EXIT,
    CHANNEL_FAILED,
    CHANNEL_STDERR,
    CHANNEL_STDIN,
    CHANNEL_STDIN_EOF,
    CHANNEL_STDOUT,
    CHUNK_SIZE,
    MAX_FRAME,
    TICKET_HEADER,
)


def _context() -> ssl.SSLContext | None:
    if not os.environ[ATTACH_URL].startswith("wss://"):
        return None
    context = ssl.create_default_context(cafile=os.environ.get(ATTACH_CA_FILE) or None)
    if certificate := os.environ.get(ATTACH_CERTIFICATE):
        context.load_cert_chain(certificate, os.environ.get(ATTACH_KEY) or None)
    return context


def _read_stdin(loop: asyncio.AbstractEventLoop, chunks: asyncio.Queue[bytes]) -> None:
    # A daemon thread, so a read still blocked at exit never delays the helper.
    source = sys.stdin.buffer
    while True:
        try:
            chunk = os.read(source.fileno(), CHUNK_SIZE)
        except OSError:
            chunk = b""
        loop.call_soon_threadsafe(chunks.put_nowait, chunk)
        if not chunk:
            return


async def _forward_stdin(socket: aiohttp.ClientWebSocketResponse) -> None:
    chunks: asyncio.Queue[bytes] = asyncio.Queue()
    threading.Thread(
        target=_read_stdin, args=(asyncio.get_running_loop(), chunks), daemon=True
    ).start()
    while chunk := await chunks.get():
        await socket.send_bytes(bytes((CHANNEL_STDIN,)) + chunk)
    await socket.send_bytes(bytes((CHANNEL_STDIN_EOF,)))


def _write(stream: int, data: bytes) -> None:
    target = sys.stdout.buffer if stream == CHANNEL_STDOUT else sys.stderr.buffer
    target.write(data)
    target.flush()


async def _attach() -> int:
    ticket = os.environ.pop(ATTACH_TICKET)
    context = _context()
    timeout = aiohttp.ClientWSTimeout(ws_close=10.0)
    async with (
        aiohttp.ClientSession() as http,
        http.ws_connect(
            os.environ[ATTACH_URL],
            headers={TICKET_HEADER: ticket},
            ssl=context if context is not None else True,
            max_msg_size=MAX_FRAME,
            heartbeat=20.0,
            timeout=timeout,
        ) as socket,
    ):
        forwarder = (
            asyncio.create_task(_forward_stdin(socket))
            if os.environ.get(ATTACH_STDIN) == "1"
            else None
        )
        try:
            async for message in socket:
                if message.type is not aiohttp.WSMsgType.BINARY or not message.data:
                    return ATTACH_LOST
                data = bytes(message.data)
                channel, payload = data[0], data[1:]
                if channel in (CHANNEL_STDOUT, CHANNEL_STDERR):
                    await asyncio.to_thread(_write, channel, payload)
                elif channel == CHANNEL_EXIT:
                    return ATTACH_EXITED
                elif channel == CHANNEL_FAILED:
                    return ATTACH_FAILED
                else:
                    return ATTACH_LOST
            return ATTACH_LOST
        finally:
            if forwarder is not None:
                forwarder.cancel()
                await asyncio.gather(forwarder, return_exceptions=True)


def main() -> None:
    try:
        code = asyncio.run(_attach())
    except Exception:
        code = ATTACH_LOST
    sys.exit(code)


if __name__ == "__main__":
    main()
