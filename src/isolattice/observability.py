"""Audit logging, bounded event retention, output redaction and diagnostics."""

from __future__ import annotations

import asyncio
import collections
import dataclasses
import hashlib
import hmac
import json
import os
import re
from abc import abstractmethod
from collections.abc import AsyncIterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, ClassVar, Self, cast, override

from ._async import raise_combined
from .contracts import ExtensionPoint
from .errors import SandboxError, SandboxStateError
from .events import EventSink, SandboxEvent
from .models import BackendReport, ExecutionResult, OutputChunk

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Iterable
    from types import TracebackType

__all__ = [
    "AuditLogConfiguration",
    "AuditLogError",
    "AuditLogEventSink",
    "AuditLogSummary",
    "AuditLogVerification",
    "FanOutEventSink",
    "FanOutEventSinkConfiguration",
    "InstanceDiagnostics",
    "OutputRedactionRequest",
    "RecordingEventSink",
    "RecordingEventSinkConfiguration",
    "RedactingEventSink",
    "RedactingEventSinkConfiguration",
    "RedactionRequest",
    "Redactor",
    "RedactorConfiguration",
    "RegexRedactor",
    "RegexRedactorConfiguration",
    "SandboxDiagnostics",
    "SandboxHealth",
    "SecretRedactor",
    "SecretRedactorConfiguration",
    "verify_audit_log",
]

_GENESIS = "0" * 64
_GAP = "audit.gap"


# Redaction


@dataclass(frozen=True, slots=True)
class RedactionRequest:
    """Bytes to inspect or redact.

    Attributes:
        data: The bytes to inspect.
        truncated: Whether ``data`` was cut off by a capture limit, so a value may
            be present only partially at its end.
    """

    data: bytes = field(repr=False)
    truncated: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.data, bytes):
            raise TypeError("data must be bytes")
        if not isinstance(self.truncated, bool):
            raise TypeError("truncated must be a bool")


def _replacement(value: object) -> None:
    if not isinstance(value, bytes):
        raise TypeError("replacement must be bytes")


@dataclass(frozen=True, slots=True)
class SecretRedactorConfiguration:
    """Configuration for :class:`SecretRedactor`.

    Attributes:
        secrets: The values to replace, normalized to unique UTF-8 bytes; each must
            be at least ``min_length`` bytes. Excluded from ``repr()``.
        replacement: Bytes written in place of each occurrence.
        min_length: The shortest accepted secret, to avoid redacting common text.

    Raises:
        TypeError: If a secret is not ``str`` or ``bytes``.
        ValueError: If no secrets are given or one is shorter than ``min_length``.
    """

    secrets: Iterable[str | bytes] = field(repr=False)
    replacement: bytes = b"[REDACTED]"
    min_length: int = 4

    def __post_init__(self) -> None:
        _replacement(self.replacement)
        if type(self.min_length) is not int or self.min_length < 1:
            raise ValueError("min_length must be a positive integer")
        if isinstance(self.secrets, (str, bytes)):
            raise TypeError("secrets must be an iterable of str or bytes values")
        values: dict[bytes, None] = {}
        for secret in self.secrets:
            if isinstance(secret, str):
                secret = secret.encode()
            if not isinstance(secret, bytes):
                raise TypeError("secrets must be str or bytes")
            if len(secret) < self.min_length:
                raise ValueError(f"secrets must be at least {self.min_length} bytes")
            values[secret] = None
        if not values:
            raise ValueError("at least one secret is required")
        object.__setattr__(self, "secrets", tuple(values))


@dataclass(frozen=True, slots=True)
class RegexRedactorConfiguration:
    """Configuration for :class:`RegexRedactor`.

    Attributes:
        patterns: Byte patterns or compiled byte patterns, normalized to a tuple of
            compiled patterns.
        max_match: The longest match to recognize across stream chunks; streamed
            matches longer than this may be emitted unredacted.
        replacement: Bytes written in place of each match.

    Raises:
        TypeError: If a pattern is not a byte pattern.
        ValueError: If no patterns are given, a pattern matches the empty string or
            ``max_match`` is not positive.
    """

    patterns: Iterable[bytes | re.Pattern[bytes]]
    max_match: int
    replacement: bytes = b"[REDACTED]"

    def __post_init__(self) -> None:
        _replacement(self.replacement)
        if type(self.max_match) is not int or self.max_match < 1:
            raise ValueError("max_match must be a positive integer")
        if isinstance(self.patterns, (str, bytes)):
            raise TypeError("patterns must be an iterable of byte patterns")
        compiled: list[re.Pattern[bytes]] = []
        for pattern in self.patterns:
            if isinstance(pattern, bytes):
                pattern = re.compile(pattern)
            if not isinstance(pattern, re.Pattern) or not isinstance(pattern.pattern, bytes):
                raise TypeError("patterns must be bytes or compiled byte patterns")
            if pattern.fullmatch(b"") is not None:
                raise ValueError("a pattern must not match the empty string")
            compiled.append(pattern)
        if not compiled:
            raise ValueError("at least one pattern is required")
        object.__setattr__(self, "patterns", tuple(compiled))


@dataclass(frozen=True, slots=True)
class RedactorConfiguration:
    """Settings shared by every :class:`Redactor`.

    Attributes:
        replacement: Bytes written in place of each span.

    Raises:
        TypeError: If ``replacement`` is not ``bytes``.
    """

    replacement: bytes = b"[REDACTED]"

    def __post_init__(self) -> None:
        if not isinstance(self.replacement, bytes):
            raise TypeError("replacement must be bytes")


@dataclass(frozen=True, slots=True)
class OutputRedactionRequest:
    """An output stream for :meth:`Redactor.redact_output`.

    Attributes:
        chunks: The stream to redact, for example ``ExecutionHandle.output()``.

    Raises:
        TypeError: If ``chunks`` is not an asynchronous iterable.
    """

    chunks: AsyncIterable[OutputChunk]

    def __post_init__(self) -> None:
        if not isinstance(self.chunks, AsyncIterable):
            raise TypeError("chunks must be an asynchronous iterable of OutputChunk values")


class Redactor(ExtensionPoint):
    """Replaces sensitive byte sequences in workload output.

    Subclasses report the spans to replace; the base class applies them to whole
    buffers, execution results and output streams. Streams hold back the last
    ``max_match - 1`` bytes of each stream so a value split across chunks is still
    replaced. Redaction is a defense in depth for logs and responses, not a
    confidentiality boundary: an encoded, transformed or partially printed secret is
    not recognized unless a subclass reports it. Contract version 4 configures the
    base class with a :class:`RedactorConfiguration` and passes one
    :class:`OutputRedactionRequest` to ``redact_output``.

    Args:
        configuration: Shared settings; the default replacement when omitted.
    """

    contract_version: ClassVar[int] = 4

    def __init__(self, configuration: RedactorConfiguration | None = None, /) -> None:
        if configuration is None:
            configuration = RedactorConfiguration()
        if not isinstance(configuration, RedactorConfiguration):
            raise TypeError("configuration must be a RedactorConfiguration")
        self._replacement = configuration.replacement

    @property
    @abstractmethod
    def max_match(self) -> int:
        """The longest span, in bytes, the redactor can report."""

    @abstractmethod
    def spans(self, request: RedactionRequest, /) -> Iterable[tuple[int, int]]:
        """Return ``(start, end)`` spans of ``request.data`` to replace."""

    def redact(self, request: RedactionRequest, /) -> bytes:
        """Return ``request.data`` with every reported span replaced.

        Raises:
            TypeError: If ``request`` is not a :class:`RedactionRequest`.
            ValueError: If the redactor reports a span outside the data.
        """
        if not isinstance(request, RedactionRequest):
            raise TypeError("request must be a RedactionRequest")
        data = request.data
        merged: list[list[int]] = []
        for start, end in sorted(self.spans(request)):
            if not 0 <= start < end <= len(data):
                raise ValueError("redactor reported a span outside the data")
            if merged and start < merged[-1][1]:
                merged[-1][1] = max(merged[-1][1], end)
            else:
                merged.append([start, end])
        if not merged:
            return data
        parts: list[bytes] = []
        position = 0
        for start, end in merged:
            parts += (data[position:start], self._replacement)
            position = end
        parts.append(data[position:])
        return b"".join(parts)

    def redact_result(self, result: ExecutionResult) -> ExecutionResult:
        """Return ``result`` with its captured stdout and stderr redacted."""
        if not isinstance(result, ExecutionResult):
            raise TypeError("result must be an ExecutionResult")
        return dataclasses.replace(
            result,
            stdout=self.redact(RedactionRequest(result.stdout, truncated=result.stdout_truncated)),
            stderr=self.redact(RedactionRequest(result.stderr, truncated=result.stderr_truncated)),
        )

    async def redact_output(
        self, request: OutputRedactionRequest, /
    ) -> AsyncGenerator[OutputChunk, None]:
        """Yield ``request.chunks`` with spans replaced, including spans split across chunks.

        Each stream withholds at most ``max_match - 1`` bytes until more output
        arrives or the stream ends.

        Raises:
            TypeError: If ``request`` is not an :class:`OutputRedactionRequest`, or the
                stream yields something other than ``OutputChunk`` values.
        """
        if not isinstance(request, OutputRedactionRequest):
            raise TypeError("request must be an OutputRedactionRequest")
        chunks = request.chunks
        hold = max(0, self.max_match - 1)
        pending = {"stdout": b"", "stderr": b""}
        async for chunk in chunks:
            if not isinstance(chunk, OutputChunk):
                raise TypeError("chunks must yield OutputChunk values")
            buffer = pending[chunk.stream] + chunk.data
            cut = max(0, len(buffer) - hold)
            # A span crossing the cut is complete in the buffer; emit it whole.
            for start, end in sorted(self.spans(RedactionRequest(buffer))):
                if start < cut < end:
                    cut = end
            pending[chunk.stream] = buffer[cut:]
            if cut:
                yield OutputChunk(chunk.stream, self.redact(RedactionRequest(buffer[:cut])))
        for stream, rest in pending.items():
            if rest:
                yield OutputChunk(stream, self.redact(RedactionRequest(rest)))  # pyrefly: ignore[bad-argument-type]


class SecretRedactor(Redactor):
    """Replaces exact occurrences of known secret values.

    String secrets are matched in their UTF-8 encoding. At a capture-limit
    truncation, a trailing partial occurrence of a secret is also replaced.
    """

    def __init__(self, configuration: SecretRedactorConfiguration, /) -> None:
        if not isinstance(configuration, SecretRedactorConfiguration):
            raise TypeError("configuration must be a SecretRedactorConfiguration")
        super().__init__(RedactorConfiguration(configuration.replacement))
        secrets = cast("tuple[bytes, ...]", configuration.secrets)
        self._secrets = tuple(sorted(secrets, key=len, reverse=True))
        self._pattern = re.compile(b"|".join(map(re.escape, self._secrets)))

    @property
    @override
    def max_match(self) -> int:
        return len(self._secrets[0])

    @override
    def spans(self, request: RedactionRequest, /) -> Iterable[tuple[int, int]]:
        data = request.data
        found = [match.span() for match in self._pattern.finditer(data)]
        if request.truncated:
            for secret in self._secrets:
                for length in range(min(len(secret) - 1, len(data)), 0, -1):
                    if data.endswith(secret[:length]):
                        found.append((len(data) - length, len(data)))
                        break
        return found


class RegexRedactor(Redactor):
    """Replaces matches of byte regular expressions."""

    def __init__(self, configuration: RegexRedactorConfiguration, /) -> None:
        if not isinstance(configuration, RegexRedactorConfiguration):
            raise TypeError("configuration must be a RegexRedactorConfiguration")
        super().__init__(RedactorConfiguration(configuration.replacement))
        self._patterns = cast("tuple[re.Pattern[bytes], ...]", configuration.patterns)
        self._max_match = configuration.max_match

    @property
    @override
    def max_match(self) -> int:
        return self._max_match

    @override
    def spans(self, request: RedactionRequest, /) -> Iterable[tuple[int, int]]:
        return [
            match.span()
            for pattern in self._patterns
            for match in pattern.finditer(request.data)
            if match.end() > match.start()
        ]


# Event sinks


@dataclass(frozen=True, slots=True)
class RedactingEventSinkConfiguration:
    """Configuration for :class:`RedactingEventSink`.

    Attributes:
        sink: The sink that receives redacted events.
        redactor: The redactor applied to string detail values.
    """

    sink: EventSink
    redactor: Redactor

    def __post_init__(self) -> None:
        if not isinstance(self.sink, EventSink):
            raise TypeError("sink must be an EventSink")
        if not isinstance(self.redactor, Redactor):
            raise TypeError("redactor must be a Redactor")


class RedactingEventSink(EventSink):
    """Redacts string detail values before forwarding events to another sink.

    Events never carry workload output; this covers caller-chosen values such as
    artifact keys that may embed tenant or secret material.
    """

    def __init__(self, configuration: RedactingEventSinkConfiguration, /) -> None:
        if not isinstance(configuration, RedactingEventSinkConfiguration):
            raise TypeError("configuration must be a RedactingEventSinkConfiguration")
        self._sink = configuration.sink
        self._redactor = configuration.redactor

    @override
    def emit(self, event: SandboxEvent) -> None:
        detail = {
            name: self._redactor.redact(RedactionRequest(value.encode())).decode(errors="replace")
            if isinstance(value, str)
            else value
            for name, value in event.detail.items()
        }
        self._sink.emit(dataclasses.replace(event, detail=detail))


@dataclass(frozen=True, slots=True)
class FanOutEventSinkConfiguration:
    """The sinks a :class:`FanOutEventSink` forwards to.

    Attributes:
        sinks: One or more sinks, in delivery order; normalized to a tuple.

    Raises:
        TypeError: If ``sinks`` is not a non-empty sequence of ``EventSink`` values.
    """

    sinks: Sequence[EventSink]

    def __post_init__(self) -> None:
        if isinstance(self.sinks, (str, bytes)) or not isinstance(self.sinks, Sequence):
            raise TypeError("sinks must be a sequence of EventSink values")
        if not self.sinks or not all(isinstance(sink, EventSink) for sink in self.sinks):
            raise TypeError("FanOutEventSink requires one or more EventSink values")
        object.__setattr__(self, "sinks", tuple(self.sinks))


class FanOutEventSink(EventSink):
    """Forwards every event to several sinks in order.

    Every sink receives the event even if an earlier one raises; the failures
    are then raised together.

    Args:
        configuration: The sinks, in delivery order.
    """

    def __init__(self, configuration: FanOutEventSinkConfiguration, /) -> None:
        if not isinstance(configuration, FanOutEventSinkConfiguration):
            raise TypeError("configuration must be a FanOutEventSinkConfiguration")
        self._sinks = tuple(configuration.sinks)

    @override
    def emit(self, event: SandboxEvent) -> None:
        failures: list[BaseException] = []
        for sink in self._sinks:
            try:
                sink.emit(event)
            except Exception as error:
                failures.append(error)
        raise_combined("event sinks failed", *failures)


@dataclass(frozen=True, slots=True)
class RecordingEventSinkConfiguration:
    """Retention of a :class:`RecordingEventSink`.

    Attributes:
        capacity: The maximum number of retained events.

    Raises:
        ValueError: If ``capacity`` is not a positive integer.
    """

    capacity: int = 1000

    def __post_init__(self) -> None:
        if type(self.capacity) is not int or self.capacity < 1:
            raise ValueError("capacity must be a positive integer")


class RecordingEventSink(EventSink):
    """Keeps the most recent events in memory, evicting the oldest beyond ``capacity``.

    Args:
        configuration: The retention; 1000 events when omitted.
    """

    def __init__(self, configuration: RecordingEventSinkConfiguration | None = None, /) -> None:
        if configuration is None:
            configuration = RecordingEventSinkConfiguration()
        if not isinstance(configuration, RecordingEventSinkConfiguration):
            raise TypeError("configuration must be a RecordingEventSinkConfiguration")
        self._events: collections.deque[SandboxEvent] = collections.deque(
            maxlen=configuration.capacity
        )
        self._evicted = 0

    @override
    def emit(self, event: SandboxEvent) -> None:
        if len(self._events) == self._events.maxlen:
            self._evicted += 1
        self._events.append(event)

    @property
    def events(self) -> tuple[SandboxEvent, ...]:
        """The retained events, oldest first."""
        return tuple(self._events)

    @property
    def evicted(self) -> int:
        """How many events were discarded to respect ``capacity``."""
        return self._evicted

    def clear(self) -> None:
        """Discard the retained events and reset the eviction count."""
        self._events.clear()
        self._evicted = 0


# Audit log


class AuditLogError(SandboxError):
    """An audit log could not be written, or failed verification."""


@dataclass(frozen=True, slots=True)
class AuditLogSummary:
    """A verified audit log.

    Attributes:
        records: Verified records, including gap records.
        events: Records that describe lifecycle events.
        dropped: Events reported as dropped by gap records.
        last_digest: The digest of the final record, or 64 zeros when empty.
    """

    records: int
    events: int
    dropped: int
    last_digest: str


def _digest(record: dict[str, object], key: bytes | None) -> str:
    payload = json.dumps(record, sort_keys=True, separators=(",", ":")).encode()
    if key is None:
        return hashlib.sha256(payload).hexdigest()
    return hmac.new(key, payload, hashlib.sha256).hexdigest()


def _verify(path: Path, key: bytes | None) -> AuditLogSummary:
    records = events = dropped = 0
    previous = _GENESIS
    try:
        handle = path.open("rb")
    except FileNotFoundError:
        return AuditLogSummary(0, 0, 0, _GENESIS)
    except OSError as error:
        raise AuditLogError(f"audit log {path} cannot be read") from error
    with handle:
        for number, line in enumerate(handle, 1):
            if not line.endswith(b"\n"):
                raise AuditLogError(f"audit record {number} is incomplete")
            try:
                record = json.loads(line)
            except ValueError as error:
                raise AuditLogError(f"audit record {number} is not JSON") from error
            if not isinstance(record, dict):
                raise AuditLogError(f"audit record {number} is not an object")
            digest = record.pop("digest", None)
            if record.get("seq") != number or record.get("prev") != previous:
                raise AuditLogError(f"audit record {number} breaks the chain")
            if not isinstance(digest, str) or not hmac.compare_digest(digest, _digest(record, key)):
                raise AuditLogError(f"audit record {number} has an invalid digest")
            if record.get("kind") == _GAP:
                count = record.get("dropped")
                if type(count) is not int or count < 1:
                    raise AuditLogError(f"audit record {number} has an invalid gap")
                dropped += count
            else:
                events += 1
            records, previous = number, digest
    return AuditLogSummary(records, events, dropped, previous)


@dataclass(frozen=True, slots=True)
class AuditLogVerification:
    """An audit log to verify with :func:`verify_audit_log`.

    Attributes:
        path: The audit log, normalized to a ``Path``; a missing file is an empty,
            valid log.
        key: The HMAC key the log was written with, if any. Excluded from ``repr()``.
    """

    path: str | os.PathLike[str]
    key: bytes | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        if not isinstance(self.path, (str, os.PathLike)):
            raise TypeError("path must be a path")
        if self.key is not None and not isinstance(self.key, bytes):
            raise TypeError("key must be bytes")
        object.__setattr__(self, "path", Path(self.path))


async def verify_audit_log(request: AuditLogVerification, /) -> AuditLogSummary:
    """Verify the hash chain of an audit log written by :class:`AuditLogEventSink`.

    Raises:
        TypeError: If ``request`` is not an :class:`AuditLogVerification`.
        AuditLogError: If a record is incomplete, altered, reordered or removed
            (except removal of whole trailing records, which needs an external
            record of the last digest to detect).
    """
    if not isinstance(request, AuditLogVerification):
        raise TypeError("request must be an AuditLogVerification")
    return await asyncio.to_thread(_verify, Path(request.path), request.key)


def _append(path: Path, lines: list[bytes], fsync: bool) -> None:
    flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_BINARY", 0)
    descriptor = os.open(path, flags, 0o600)
    try:
        payload = b"".join(lines)
        while payload:
            written = os.write(descriptor, payload)
            payload = payload[written:]
        if fsync:
            os.fsync(descriptor)
    finally:
        os.close(descriptor)


@dataclass(frozen=True, slots=True)
class AuditLogConfiguration:
    """Configuration for :class:`AuditLogEventSink`.

    Attributes:
        path: The log file, normalized to a ``Path``; created with mode 0600 when
            missing.
        key: Optional HMAC key of at least 32 bytes. Excluded from ``repr()``.
        max_queued: Events held in memory while the writer catches up.
        fsync: Flush every batch to stable storage.

    Raises:
        TypeError: If ``path`` is not a path or ``fsync`` is not a bool.
        ValueError: If ``key`` is shorter than 32 bytes or ``max_queued`` is not
            positive.
    """

    path: str | os.PathLike[str]
    key: bytes | None = field(default=None, repr=False)
    max_queued: int = 1024
    fsync: bool = True

    def __post_init__(self) -> None:
        if not isinstance(self.path, (str, os.PathLike)):
            raise TypeError("path must be a path")
        if self.key is not None and (not isinstance(self.key, bytes) or len(self.key) < 32):
            raise ValueError("key must be at least 32 bytes")
        if type(self.max_queued) is not int or self.max_queued < 1:
            raise ValueError("max_queued must be a positive integer")
        if not isinstance(self.fsync, bool):
            raise TypeError("fsync must be a bool")
        object.__setattr__(self, "path", Path(self.path))


class AuditLogEventSink(EventSink):
    """Appends lifecycle events to a tamper-evident JSON Lines file.

    Every record holds a sequence number, the previous record's digest and its own
    SHA-256 digest, or HMAC-SHA256 digest when ``key`` is given, so
    :func:`verify_audit_log` detects altered, reordered or removed records. Without
    a key, an attacker who can rewrite the whole file can recompute the chain;
    keep the key, or an external copy of the last digest, away from that attacker.

    ``emit`` never blocks: events wait in a bounded queue and a background task
    appends them. When the queue is full the event is dropped and the next write
    records an ``audit.gap`` record with the number of dropped events, so loss is
    always visible in the log. Use the sink as an async context manager; entry
    verifies any existing log and continues its chain, exit writes the remaining
    events. Only one writer may use a file at a time.
    """

    def __init__(self, configuration: AuditLogConfiguration, /) -> None:
        if not isinstance(configuration, AuditLogConfiguration):
            raise TypeError("configuration must be an AuditLogConfiguration")
        self._path = Path(configuration.path)
        self._key = configuration.key
        self._fsync = configuration.fsync
        self._queue: collections.deque[SandboxEvent] = collections.deque()
        self._max_queued = configuration.max_queued
        self._dropped = 0
        self._wakeup = asyncio.Event()
        self._writer: asyncio.Task[None] | None = None
        self._closing = False
        self._sequence = 0
        self._previous: str = _GENESIS
        self._failure: BaseException | None = None

    @property
    def dropped(self) -> int:
        """Events dropped because the queue was full and not yet logged as a gap."""
        return self._dropped

    async def __aenter__(self) -> Self:
        if self._writer is not None or self._closing:
            raise SandboxStateError("an audit log sink can be opened only once")
        summary = await asyncio.to_thread(_verify, self._path, self._key)
        self._sequence, self._previous = summary.records, summary.last_digest
        self._writer = asyncio.create_task(self._write_loop(), name="isolattice-audit-log")
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self._closing = True
        self._wakeup.set()
        if self._writer is not None:
            await asyncio.shield(self._writer)
        if self._failure is not None:
            raise AuditLogError(f"audit log {self._path} could not be written") from self._failure

    @override
    def emit(self, event: SandboxEvent) -> None:
        if self._writer is None or self._closing:
            raise SandboxStateError("the audit log sink is not open")
        if self._failure is not None:
            raise AuditLogError("the audit log writer failed") from self._failure
        if len(self._queue) >= self._max_queued:
            self._dropped += 1
        else:
            self._queue.append(event)
        self._wakeup.set()

    def _record(self, fields: dict[str, object]) -> bytes:
        self._sequence += 1
        record = {"seq": self._sequence, "prev": self._previous, **fields}
        record["digest"] = self._previous = _digest(record, self._key)
        return json.dumps(record, sort_keys=True, separators=(",", ":")).encode() + b"\n"

    async def _write_loop(self) -> None:
        while True:
            await self._wakeup.wait()
            self._wakeup.clear()
            if not self._queue and not self._dropped:
                if self._closing:
                    return
                continue
            sequence, previous = self._sequence, self._previous
            dropped, batch = self._dropped, list(self._queue)
            self._queue.clear()
            self._dropped = 0
            lines = [self._record({"kind": _GAP, "dropped": dropped})] if dropped else []
            lines += [
                self._record(
                    {
                        "kind": event.kind.value,
                        "time": event.timestamp.isoformat(),
                        "sandbox_id": event.sandbox_id,
                        "backend": event.backend,
                        "execution_id": event.execution_id,
                        "detail": dict(event.detail),
                    }
                )
                for event in batch
            ]
            try:
                await asyncio.to_thread(_append, self._path, lines, self._fsync)
            except Exception as error:
                self._sequence, self._previous = sequence, previous
                self._failure = error
                return
            self._wakeup.set()


# Diagnostics


@dataclass(frozen=True, slots=True)
class InstanceDiagnostics:
    """Runtime state of one sandbox instance, without workload data.

    Attributes:
        sandbox_id: The instance identifier.
        backend: The backend name recorded in events.
        state: ``ready``, ``stopping``, ``closed`` or ``failed``.
        active_executions: Executions that have not finished.
        pending_late_cleanups: Background cleanups still running after a deadline.
        unobserved_failures: Failed executions whose result was never awaited.
        cleanup_failures: Recorded cleanup failures.
    """

    sandbox_id: str
    backend: str
    state: str
    active_executions: int
    pending_late_cleanups: int
    unobserved_failures: int
    cleanup_failures: int


@dataclass(frozen=True, slots=True)
class SandboxDiagnostics:
    """Runtime state of a :class:`~isolattice.Sandbox` owner, without workload data.

    Attributes:
        state: ``open``, ``closing``, ``closed`` or ``failed``.
        backend: The backend class name.
        version: The installed Isolattice version.
        instances: Every instance the owner still tracks.
        admitting: Accepted admissions that have not yet settled.
        unreconciled_admissions: Preparations whose resource release is unverified.
        pending_claims: Claims awaiting release after verified backend cleanup.
        occupied_slots: Distinct instance IDs consuming the owner's capacity.
    """

    state: str
    backend: str
    version: str
    instances: tuple[InstanceDiagnostics, ...]
    admitting: int = 0
    unreconciled_admissions: int = 0
    pending_claims: int = 0
    occupied_slots: int = 0

    @property
    def healthy(self) -> bool:
        """Whether no instance reports pending, unobserved or failed cleanup."""
        return (
            self.state in {"open", "closed"}
            and not self.unreconciled_admissions
            and not self.pending_claims
            and not any(
                item.pending_late_cleanups
                or item.unobserved_failures
                or item.cleanup_failures
                or item.state == "failed"
                for item in self.instances
            )
        )


@dataclass(frozen=True, slots=True)
class SandboxHealth:
    """A live health and capacity reading of a :class:`~isolattice.Sandbox` owner.

    Attributes:
        backend_available: Whether discovery just reported the backend available.
        report: The fresh discovery report, or ``None`` when discovery failed.
        error: Why discovery failed or the backend is unavailable.
        diagnostics: In-memory owner state at the time of the reading.
        max_instances: The owner's instance capacity, or ``None`` when unbounded.
    """

    backend_available: bool
    report: BackendReport | None
    error: str | None
    diagnostics: SandboxDiagnostics
    max_instances: int | None

    @property
    def instances(self) -> int:
        """Instances the owner currently tracks."""
        return len(self.diagnostics.instances)

    @property
    def remaining_capacity(self) -> int | None:
        """Instances that can still be created, or ``None`` when unbounded."""
        if self.max_instances is None:
            return None
        occupied = max(self.instances, self.diagnostics.occupied_slots)
        return max(0, self.max_instances - occupied)

    @property
    def healthy(self) -> bool:
        """Whether the backend is available and no cleanup is pending or failed."""
        return self.backend_available and self.diagnostics.healthy

    @property
    def accepting(self) -> bool:
        """Whether ``create()`` can currently admit another instance."""
        return self.healthy and self.diagnostics.state == "open" and self.remaining_capacity != 0
