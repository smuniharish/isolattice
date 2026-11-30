"""Durable server journal for idempotent operations and session ownership.

Session rows are written before a backend allocates anything, so a restarted server
can reconcile every session that was not closed. SQLite is used through a single
connection on a worker thread; every call is short and serialized by a lock.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from contextlib import contextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal, cast

from .._async import raise_combined, raise_with_cleanup, run_owned, settle
from ..errors import SandboxBackendError

if TYPE_CHECKING:
    from collections.abc import Callable, Generator
    from pathlib import Path

    from ._wire import JSON

type OperationState = Literal["accepted", "completed", "failed"]
type SessionState = Literal[
    "preparing", "open", "closing", "cleanup_pending", "unreconciled", "released", "closed"
]

_SCHEMA = """
CREATE TABLE IF NOT EXISTS operations (
    owner TEXT NOT NULL,
    key TEXT NOT NULL,
    digest TEXT NOT NULL,
    state TEXT NOT NULL,
    response TEXT,
    session TEXT,
    created REAL NOT NULL,
    PRIMARY KEY (owner, key)
);
CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY,
    owner TEXT NOT NULL,
    state TEXT NOT NULL,
    detail TEXT,
    updated REAL NOT NULL
);
"""


@contextmanager
def _transaction(connection: sqlite3.Connection) -> Generator[None, None, None]:
    connection.execute("BEGIN IMMEDIATE")
    try:
        yield
        connection.execute("COMMIT")
    except BaseException as error:
        try:
            connection.execute("ROLLBACK")
        except BaseException as rollback_error:
            raise_with_cleanup("journal transaction and rollback failed", error, rollback_error)
        raise


@dataclass(frozen=True, slots=True)
class Operation:
    digest: str
    state: OperationState
    response: JSON | None
    session: str | None


@dataclass(frozen=True, slots=True)
class SessionRecord:
    sandbox_id: str
    owner: str
    state: SessionState
    detail: str | None


class Journal:
    """Write-ahead record of accepted operations and owned sessions."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self._connection: sqlite3.Connection | None = None
        self._lock = asyncio.Lock()

    async def open(self) -> None:
        def connect() -> sqlite3.Connection:
            connection = sqlite3.connect(
                self._path,
                check_same_thread=False,
                autocommit=True,
            )
            try:
                connection.execute("PRAGMA journal_mode=WAL")
                connection.execute("PRAGMA synchronous=FULL")
                connection.executescript(_SCHEMA)
            except BaseException:
                connection.close()
                raise
            return connection

        async with self._lock:
            if self._connection is not None:
                raise RuntimeError("the remote journal is already open")
            opening = asyncio.create_task(asyncio.to_thread(connect))
            opened = await settle(opening)
            if opened.error is not None:
                raise_combined("journal open failed", opened.error, opened.interrupted)
            connection = opening.result()
            self._connection = connection
            if opened.interrupted is not None:
                closed = await settle(asyncio.create_task(asyncio.to_thread(connection.close)))
                if closed.error is None:
                    self._connection = None
                raise_with_cleanup(
                    "journal open was cancelled and cleanup failed",
                    opened.interrupted,
                    closed.error,
                    closed.interrupted,
                )

    async def close(self) -> None:
        async with self._lock:
            connection = self._connection
            if connection is not None:
                closed = await settle(asyncio.create_task(asyncio.to_thread(connection.close)))
                if closed.error is None:
                    self._connection = None
                raise_combined("journal close failed", closed.error, closed.interrupted)

    async def _run[T](self, action: Callable[[sqlite3.Connection], T]) -> T:
        async with self._lock:
            connection = self._connection
            if connection is None:
                raise RuntimeError("the remote journal is closed")
            return await run_owned(asyncio.to_thread(action, connection))

    async def begin_operation(
        self, owner: str, key: str, digest: str, session: str
    ) -> Operation | None:
        """Record a new accepted operation, or return the existing one for ``key``."""

        def begin(connection: sqlite3.Connection) -> Operation | None:
            with _transaction(connection):
                row = connection.execute(
                    "SELECT digest, state, response, session FROM operations "
                    "WHERE owner = ? AND key = ?",
                    (owner, key),
                ).fetchone()
                if row is not None:
                    return _operation(row)
                now = time.time()
                connection.execute(
                    "INSERT INTO operations VALUES (?, ?, ?, 'accepted', NULL, ?, ?)",
                    (owner, key, digest, session, now),
                )
                connection.execute(
                    "INSERT INTO sessions VALUES (?, ?, 'preparing', NULL, ?)",
                    (session, owner, now),
                )
                return None

        return await self._run(begin)

    async def operation(self, owner: str, key: str) -> Operation | None:
        def find(connection: sqlite3.Connection) -> Operation | None:
            row = connection.execute(
                "SELECT digest, state, response, session FROM operations "
                "WHERE owner = ? AND key = ?",
                (owner, key),
            ).fetchone()
            return None if row is None else _operation(row)

        return await self._run(find)

    async def finish_operation(
        self, owner: str, key: str, state: OperationState, response: JSON
    ) -> None:
        encoded = json.dumps(response, separators=(",", ":"))

        def finish(connection: sqlite3.Connection) -> None:
            with _transaction(connection):
                cursor = connection.execute(
                    "UPDATE operations SET state = ?, response = ? WHERE owner = ? AND key = ?",
                    (state, encoded, owner, key),
                )
                if cursor.rowcount != 1:
                    raise SandboxBackendError("the remote operation journal record is missing")

        await self._run(finish)

    async def set_session(
        self, sandbox_id: str, state: SessionState, detail: str | None = None
    ) -> None:
        def update(connection: sqlite3.Connection) -> None:
            with _transaction(connection):
                cursor = connection.execute(
                    "UPDATE sessions SET state = ?, detail = ?, updated = ? WHERE id = ?",
                    (state, detail, time.time(), sandbox_id),
                )
                if cursor.rowcount != 1:
                    raise SandboxBackendError("the remote session journal record is missing")

        await self._run(update)

    async def session(self, sandbox_id: str) -> SessionRecord | None:
        """Return the durable state and owner of one session, when present."""

        def find(connection: sqlite3.Connection) -> SessionRecord | None:
            row = connection.execute(
                "SELECT id, owner, state, detail FROM sessions WHERE id = ?", (sandbox_id,)
            ).fetchone()
            if row is None:
                return None
            return SessionRecord(
                cast("str", row[0]),
                cast("str", row[1]),
                cast("SessionState", row[2]),
                cast("str | None", row[3]),
            )

        return await self._run(find)

    async def unfinished_sessions(self) -> tuple[SessionRecord, ...]:
        def find(connection: sqlite3.Connection) -> tuple[SessionRecord, ...]:
            rows = connection.execute(
                "SELECT id, owner, state, detail FROM sessions WHERE state != 'closed' "
                "ORDER BY updated"
            ).fetchall()
            return tuple(
                SessionRecord(
                    cast("str", row[0]),
                    cast("str", row[1]),
                    cast("SessionState", row[2]),
                    cast("str | None", row[3]),
                )
                for row in rows
            )

        return await self._run(find)

    async def fail_interrupted_operations(self, response: JSON) -> None:
        """Mark operations accepted by a previous server process as failed."""
        encoded = json.dumps(response, separators=(",", ":"))

        def fail(connection: sqlite3.Connection) -> None:
            with _transaction(connection):
                connection.execute(
                    "UPDATE operations SET state = 'failed', response = ? WHERE state = 'accepted'",
                    (encoded,),
                )

        await self._run(fail)

    async def prune(self, older_than: float) -> None:
        """Forget finished operations and closed sessions older than ``older_than``."""

        def prune(connection: sqlite3.Connection) -> None:
            with _transaction(connection):
                connection.execute(
                    "DELETE FROM operations WHERE state != 'accepted' AND created < ? "
                    "AND (session IS NULL OR EXISTS ("
                    "SELECT 1 FROM sessions WHERE id = operations.session AND state = 'closed'))",
                    (older_than,),
                )
                connection.execute(
                    "DELETE FROM sessions WHERE state = 'closed' AND updated < ?", (older_than,)
                )

        await self._run(prune)


def _operation(row: tuple[object, ...]) -> Operation:
    response = row[2]
    return Operation(
        cast("str", row[0]),
        cast("OperationState", row[1]),
        None if response is None else cast("JSON", json.loads(cast("str", response))),
        cast("str | None", row[3]),
    )
