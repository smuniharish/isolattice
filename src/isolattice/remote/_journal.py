"""Durable server journal for idempotent operations and session ownership.

Session rows are written before a backend allocates anything, so a restarted server
can reconcile every session that was not closed. SQLite is used through a single
connection on a worker thread; every call is short and serialized by a lock.
"""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import stat
import sys
import time
from contextlib import contextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal, cast

from .._async import raise_combined, raise_with_cleanup, run_owned, settle
from ..backend import RecoveryBoundary, RecoveryResource, RecoveryState
from ..errors import SandboxBackendError

if TYPE_CHECKING:
    from collections.abc import Callable, Generator
    from pathlib import Path

    from ._wire import JSON

if sys.platform == "win32":
    import msvcrt

    from ._windows_journal_security import validate_directory, validate_file
else:
    import fcntl

type OperationState = Literal["accepted", "completed", "failed"]
type SessionState = Literal[
    "preparing", "open", "closing", "cleanup_pending", "unreconciled", "released", "closed"
]

# Version 1 added ``sessions.protocol`` and ``resolutions``. Sessions journaled before
# it lack per-resource allocation intents, so ``protocol = 0`` marks them as legacy.
_SCHEMA_VERSION = 1
_PROTOCOL = 1
_MAX_EVIDENCE = 1024

_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS operations (
    owner TEXT NOT NULL,
    key TEXT NOT NULL,
    digest TEXT NOT NULL,
    state TEXT NOT NULL,
    response TEXT,
    session TEXT,
    created REAL NOT NULL,
    PRIMARY KEY (owner, key)
)""",
    """CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY,
    owner TEXT NOT NULL,
    state TEXT NOT NULL,
    detail TEXT,
    updated REAL NOT NULL,
    protocol INTEGER NOT NULL DEFAULT 0
)""",
    """CREATE TABLE IF NOT EXISTS recovery_sessions (
    session TEXT PRIMARY KEY,
    backend TEXT NOT NULL,
    allocation_token TEXT NOT NULL,
    ready INTEGER NOT NULL
)""",
    """CREATE TABLE IF NOT EXISTS recovery_resources (
    session TEXT NOT NULL,
    kind TEXT NOT NULL,
    name TEXT NOT NULL,
    identifier TEXT,
    owner_id TEXT,
    PRIMARY KEY (session, kind, name)
)""",
    """CREATE TABLE IF NOT EXISTS recovery_boundaries (
    session TEXT NOT NULL,
    execution TEXT NOT NULL,
    kind TEXT,
    name TEXT,
    identifier TEXT,
    PRIMARY KEY (session, execution)
)""",
    """CREATE TABLE IF NOT EXISTS resolutions (
    session TEXT PRIMARY KEY,
    owner TEXT NOT NULL,
    previous_state TEXT NOT NULL,
    previous_detail TEXT,
    legacy INTEGER NOT NULL,
    evidence TEXT NOT NULL,
    resolved REAL NOT NULL
)""",
)


def _migrate(connection: sqlite3.Connection) -> None:
    with _transaction(connection):
        row = connection.execute("PRAGMA user_version").fetchone()
        version = row[0] if row is not None else None
        if type(version) is not int or not 0 <= version <= _SCHEMA_VERSION:
            raise SandboxBackendError("the remote journal uses an unsupported schema version")
        if version == _SCHEMA_VERSION:
            return
        for statement in _SCHEMA:
            connection.execute(statement)
        columns = {
            cast("str", column[1])
            for column in connection.execute("PRAGMA table_info(sessions)").fetchall()
        }
        if "protocol" not in columns:
            connection.execute(
                "ALTER TABLE sessions ADD COLUMN protocol INTEGER NOT NULL DEFAULT 0"
            )
        connection.execute(f"PRAGMA user_version = {_SCHEMA_VERSION}")


def _posix_owner_is_private(info: os.stat_result) -> bool:
    if os.name != "posix":
        return True
    effective_uid = cast("Callable[[], int]", getattr(os, "geteuid", None))
    if effective_uid is None:
        raise SandboxBackendError("cannot verify the remote journal's effective user")
    return info.st_uid == effective_uid() and not info.st_mode & 0o077


def _validate_posix_ancestors(parent: Path) -> None:
    if os.name != "posix":
        return
    effective_uid = cast("Callable[[], int]", getattr(os, "geteuid", None))
    if effective_uid is None:
        raise SandboxBackendError("cannot verify the remote journal's effective user")
    trusted_owners = {0, effective_uid()}
    for ancestor in reversed(parent.parents):
        info = ancestor.stat()
        if (
            not stat.S_ISDIR(info.st_mode)
            or info.st_uid not in trusted_owners
            or (info.st_mode & 0o022 and not info.st_mode & stat.S_ISVTX)
        ):
            raise SandboxBackendError("remote journal ancestors must prevent replacement")


def _validate_file(path: Path) -> None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_nlink != 1
        or getattr(info, "st_file_attributes", 0) & 0x400
    ):
        raise SandboxBackendError("remote journal storage must not use links or special files")
    if not _posix_owner_is_private(info):
        raise SandboxBackendError("remote journal files must be owned and private to the server")
    if sys.platform == "win32":
        validate_file(path)


def _private_parent(path: Path) -> Path:
    parent = path.parent.resolve(strict=True)
    info = parent.stat()
    if not stat.S_ISDIR(info.st_mode):
        raise SandboxBackendError("the remote journal parent must be a directory")
    if not _posix_owner_is_private(info):
        raise SandboxBackendError("the remote journal directory must be owned and private")
    _validate_posix_ancestors(parent)
    if sys.platform == "win32":
        validate_directory(parent)
    if path.name == ":memory:":
        raise SandboxBackendError("the remote journal must use persistent storage")
    return parent / path.name


def _acquire_ownership(path: Path) -> int:
    lock_path = path.with_name(path.name + ".lock")
    _validate_file(lock_path)
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(lock_path, flags, 0o600)
    try:
        _validate_file(lock_path)
        opened = os.fstat(descriptor)
        current = lock_path.lstat()
        if (
            not stat.S_ISREG(opened.st_mode)
            or opened.st_nlink != 1
            or (opened.st_dev, opened.st_ino) != (current.st_dev, current.st_ino)
        ):
            raise SandboxBackendError("the remote journal ownership lock changed during opening")
        try:
            if sys.platform == "win32":
                msvcrt.locking(descriptor, msvcrt.LK_NBLCK, 1)
            else:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            raise SandboxBackendError(
                "remote journal ownership could not be acquired; it may already be owned"
            ) from error
    except BaseException as error:
        try:
            os.close(descriptor)
        except BaseException as cleanup:
            raise_with_cleanup("journal ownership acquisition and cleanup failed", error, cleanup)
        raise
    return descriptor


def _prepare_storage(path: Path) -> None:
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(path, flags, 0o600)
    except FileExistsError:
        pass
    else:
        os.close(descriptor)
    for candidate in (
        path,
        *(path.with_name(path.name + suffix) for suffix in ("-wal", "-shm", "-journal")),
    ):
        _validate_file(candidate)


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
    legacy: bool = False


def _session_record(row: tuple[object, ...]) -> SessionRecord:
    protocol = row[4]
    if type(protocol) is not int or protocol < 0:
        raise SandboxBackendError("the remote session journal record is invalid")
    return SessionRecord(
        cast("str", row[0]),
        cast("str", row[1]),
        cast("SessionState", row[2]),
        cast("str | None", row[3]),
        protocol < _PROTOCOL,
    )


class Journal:
    """Write-ahead record of accepted operations and owned sessions."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self._connection: sqlite3.Connection | None = None
        self._ownership: int | None = None
        self._lock = asyncio.Lock()

    async def open(self) -> None:
        def connect() -> None:
            path = _private_parent(self._path)
            self._ownership = _acquire_ownership(path)
            try:
                _prepare_storage(path)
                connection = sqlite3.connect(
                    path,
                    check_same_thread=False,
                    autocommit=True,
                )
                self._connection = connection
                if connection.execute("PRAGMA journal_mode=WAL").fetchone() != ("wal",):
                    raise SandboxBackendError("the remote journal requires SQLite WAL mode")
                connection.execute("PRAGMA synchronous=FULL")
                _migrate(connection)
            except BaseException as error:
                try:
                    self._close_sync()
                except BaseException as cleanup:
                    raise_with_cleanup("journal opening and cleanup failed", error, cleanup)
                raise

        async with self._lock:
            if self._connection is not None or self._ownership is not None:
                raise RuntimeError("the remote journal is already open")
            opening = asyncio.create_task(asyncio.to_thread(connect))
            opened = await settle(opening)
            if opened.error is not None:
                raise_combined("journal open failed", opened.error, opened.interrupted)
            if opened.interrupted is not None:
                try:
                    await self._close_locked()
                except BaseException as cleanup:
                    raise_with_cleanup(
                        "journal open was cancelled and cleanup failed", opened.interrupted, cleanup
                    )
                raise opened.interrupted

    def _close_sync(self) -> None:
        if self._connection is not None:
            self._connection.close()
            self._connection = None
        if self._ownership is not None:
            os.close(self._ownership)
            self._ownership = None

    async def _close_locked(self) -> None:
        connection = self._connection
        if connection is not None:
            closed = await settle(asyncio.create_task(asyncio.to_thread(connection.close)))
            if closed.error is None:
                self._connection = None
            raise_combined("journal close failed", closed.error, closed.interrupted)
        ownership = self._ownership
        if ownership is not None:
            released = await settle(asyncio.create_task(asyncio.to_thread(os.close, ownership)))
            if released.error is None:
                self._ownership = None
            raise_combined("journal ownership release failed", released.error, released.interrupted)

    async def close(self) -> None:
        async with self._lock:
            await self._close_locked()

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
                    "INSERT INTO sessions VALUES (?, ?, 'preparing', NULL, ?, ?)",
                    (session, owner, now, _PROTOCOL),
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

    async def begin_recovery(self, sandbox_id: str, backend: str, token: str) -> None:
        """Persist allocation intent before the backend can create resources."""

        def begin(connection: sqlite3.Connection) -> None:
            with _transaction(connection):
                cursor = connection.execute(
                    "INSERT INTO recovery_sessions SELECT id, ?, ?, 0 FROM sessions WHERE id = ?",
                    (backend, token, sandbox_id),
                )
                if cursor.rowcount != 1:
                    raise SandboxBackendError("the remote session journal record is missing")

        await self._run(begin)

    async def record_resource(self, sandbox_id: str, resource: RecoveryResource) -> None:
        """Persist the original backend identity of an instance-wide resource."""
        if (
            not resource.kind
            or not resource.name
            or (resource.identifier is not None and not resource.identifier)
            or (resource.owner_id is not None and not resource.owner_id)
        ):
            raise SandboxBackendError("the backend supplied incomplete recovery evidence")

        def record(connection: sqlite3.Connection) -> None:
            with _transaction(connection):
                cursor = connection.execute(
                    "INSERT INTO recovery_resources "
                    "SELECT recovery_sessions.session, ?, ?, ?, ? FROM recovery_sessions "
                    "JOIN sessions ON sessions.id = recovery_sessions.session "
                    "WHERE sessions.id = ? AND sessions.state NOT IN ('released', 'closed')",
                    (
                        resource.kind,
                        resource.name,
                        resource.identifier,
                        resource.owner_id,
                        sandbox_id,
                    ),
                )
                if cursor.rowcount != 1:
                    raise SandboxBackendError("the remote allocation intent is missing or released")

        await self._run(record)

    async def recovery_ready(self, sandbox_id: str) -> None:
        """Commit preparation after all instance-resource evidence is recorded."""

        def ready(connection: sqlite3.Connection) -> None:
            with _transaction(connection):
                cursor = connection.execute(
                    "UPDATE recovery_sessions SET ready = 1 WHERE session = ? AND ready = 0",
                    (sandbox_id,),
                )
                if cursor.rowcount != 1:
                    raise SandboxBackendError("the remote allocation intent is missing or closed")

        await self._run(ready)

    async def begin_boundary(self, sandbox_id: str, execution_id: str) -> None:
        """Persist an execution allocation intent before contacting the backend."""

        def begin(connection: sqlite3.Connection) -> None:
            with _transaction(connection):
                cursor = connection.execute(
                    "INSERT INTO recovery_boundaries "
                    "SELECT session, ?, NULL, NULL, NULL FROM recovery_sessions "
                    "WHERE session = ? AND ready = 1",
                    (execution_id, sandbox_id),
                )
                if cursor.rowcount != 1:
                    raise SandboxBackendError("the remote session recovery evidence is incomplete")

        await self._run(begin)

    async def record_boundary(
        self, sandbox_id: str, execution_id: str, kind: str, name: str, identifier: str
    ) -> None:
        """Persist an execution's original immutable backend identity."""
        if not kind or not name or not identifier:
            raise SandboxBackendError("the backend supplied incomplete boundary identity")

        def record(connection: sqlite3.Connection) -> None:
            with _transaction(connection):
                cursor = connection.execute(
                    "UPDATE recovery_boundaries SET kind = ?, name = ?, identifier = ? "
                    "WHERE session = ? AND execution = ? AND identifier IS NULL",
                    (kind, name, identifier, sandbox_id, execution_id),
                )
                if cursor.rowcount != 1:
                    raise SandboxBackendError("the remote boundary allocation intent is missing")

        await self._run(record)

    async def recovery(self, sandbox_id: str) -> RecoveryState | None:
        """Read the recorded allocation evidence without inferring missing identities."""

        def find(connection: sqlite3.Connection) -> RecoveryState | None:
            row = connection.execute(
                "SELECT backend, allocation_token, ready FROM recovery_sessions WHERE session = ?",
                (sandbox_id,),
            ).fetchone()
            if row is None:
                return None
            backend, token, ready = row
            if (
                not isinstance(backend, str)
                or not isinstance(token, str)
                or type(ready) is not int
                or ready not in (0, 1)
            ):
                raise SandboxBackendError("the remote recovery evidence is invalid")
            resources = connection.execute(
                "SELECT kind, name, identifier, owner_id FROM recovery_resources WHERE session = ?",
                (sandbox_id,),
            ).fetchall()
            boundaries = connection.execute(
                "SELECT execution, kind, name, identifier FROM recovery_boundaries "
                "WHERE session = ?",
                (sandbox_id,),
            ).fetchall()
            if any(
                not isinstance(kind, str)
                or not isinstance(name, str)
                or (identifier is not None and not isinstance(identifier, str))
                or (owner_id is not None and not isinstance(owner_id, str))
                for kind, name, identifier, owner_id in resources
            ) or any(
                not isinstance(execution, str)
                or any(item is not None and not isinstance(item, str) for item in (kind, name, uid))
                for execution, kind, name, uid in boundaries
            ):
                raise SandboxBackendError("the remote recovery evidence is invalid")
            return RecoveryState(
                backend,
                token,
                bool(ready),
                tuple(
                    RecoveryResource(kind, name, uid, owner_id)
                    for kind, name, uid, owner_id in resources
                ),
                tuple(
                    RecoveryBoundary(execution, kind, name, uid)
                    for execution, kind, name, uid in boundaries
                ),
            )

        return await self._run(find)

    async def session(self, sandbox_id: str) -> SessionRecord | None:
        """Return the durable state and owner of one session, when present."""

        def find(connection: sqlite3.Connection) -> SessionRecord | None:
            row = connection.execute(
                "SELECT id, owner, state, detail, protocol FROM sessions WHERE id = ?",
                (sandbox_id,),
            ).fetchone()
            return None if row is None else _session_record(row)

        return await self._run(find)

    async def unfinished_sessions(self) -> tuple[SessionRecord, ...]:
        def find(connection: sqlite3.Connection) -> tuple[SessionRecord, ...]:
            rows = connection.execute(
                "SELECT id, owner, state, detail, protocol FROM sessions "
                "WHERE state != 'closed' ORDER BY updated"
            ).fetchall()
            return tuple(_session_record(row) for row in rows)

        return await self._run(find)

    async def resolve(self, sandbox_id: str, evidence: str) -> None:
        """Close an unreconciled session after an operator verified its release.

        The previous state, the legacy flag and the evidence are kept in an audit
        record that pruning never removes. Backend resources are never touched.
        """
        if not evidence.strip() or len(evidence) > _MAX_EVIDENCE or not evidence.isprintable():
            raise ValueError("resolution evidence must be 1-1024 printable characters")

        def resolve(connection: sqlite3.Connection) -> None:
            with _transaction(connection):
                row = connection.execute(
                    "SELECT id, owner, state, detail, protocol FROM sessions WHERE id = ?",
                    (sandbox_id,),
                ).fetchone()
                if row is None:
                    raise SandboxBackendError("the remote session journal record is missing")
                record = _session_record(row)
                if record.state != "unreconciled":
                    raise SandboxBackendError("only unreconciled remote sessions can be resolved")
                now = time.time()
                connection.execute(
                    "INSERT INTO resolutions VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (
                        record.sandbox_id,
                        record.owner,
                        record.state,
                        record.detail,
                        int(record.legacy),
                        evidence,
                        now,
                    ),
                )
                connection.execute(
                    "UPDATE sessions SET state = 'closed', detail = ?, updated = ? WHERE id = ?",
                    ("operator resolved", now, sandbox_id),
                )

        await self._run(resolve)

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
                    "DELETE FROM recovery_resources WHERE session IN ("
                    "SELECT id FROM sessions WHERE state = 'closed' AND updated < ?)",
                    (older_than,),
                )
                connection.execute(
                    "DELETE FROM recovery_boundaries WHERE session IN ("
                    "SELECT id FROM sessions WHERE state = 'closed' AND updated < ?)",
                    (older_than,),
                )
                connection.execute(
                    "DELETE FROM recovery_sessions WHERE session IN ("
                    "SELECT id FROM sessions WHERE state = 'closed' AND updated < ?)",
                    (older_than,),
                )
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
