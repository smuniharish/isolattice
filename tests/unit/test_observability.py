"""Contract tests for audit logging, event retention, redaction and diagnostics."""

from __future__ import annotations

import asyncio
import json
import re
from typing import TYPE_CHECKING

import pytest
from hypothesis import given
from hypothesis import strategies as st

from isolattice import (
    AuditLogConfiguration,
    AuditLogError,
    AuditLogEventSink,
    AuditLogVerification,
    CancellationRequest,
    EventKind,
    EventSink,
    ExecutionResult,
    FanOutEventSink,
    FanOutEventSinkConfiguration,
    OutputChunk,
    OutputRedactionRequest,
    RecordingEventSink,
    RecordingEventSinkConfiguration,
    RedactingEventSink,
    RedactingEventSinkConfiguration,
    RedactionRequest,
    RegexRedactor,
    RegexRedactorConfiguration,
    Sandbox,
    SandboxConfiguration,
    SandboxCreateRequest,
    SandboxEvent,
    SandboxPolicy,
    SandboxStateError,
    SecretRedactor,
    SecretRedactorConfiguration,
    TerminationReport,
    verify_audit_log,
)
from isolattice.observability import Redactor
from isolattice.testing import ConformanceError, RedactorCheck, check_redactor
from tests.unit.test_async_runtime import FakeBackend, FakeSession, request

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Iterable
    from pathlib import Path

SECRETS = ("hunter22", "s3cr3t-token", "abcd")
KEY = b"k" * 32


def event(kind: EventKind = EventKind.SANDBOX_CREATED, **detail: str | int) -> SandboxEvent:
    return SandboxEvent(kind, "sandbox-1", "fake", "execution-1", detail)


def result(stdout: bytes, *, truncated: bool = False) -> ExecutionResult:
    report = TerminationReport("boundary", 1, 1, "terminated", True)
    return ExecutionResult("s", "e", 0, stdout, b"", truncated, False, 0.1, report)


def test_secret_redactor_replaces_every_occurrence() -> None:
    redactor = SecretRedactor(SecretRedactorConfiguration([*SECRETS, b"\xffbinary"]))
    data = b"user=abcd pass=hunter22 again hunter22 \xffbinary s3cr3t-token."
    assert redactor.redact(RedactionRequest(data)) == (
        b"user=[REDACTED] pass=[REDACTED] again [REDACTED] [REDACTED] [REDACTED]."
    )
    assert redactor.redact(RedactionRequest(b"nothing here")) == b"nothing here"
    assert (
        SecretRedactor(SecretRedactorConfiguration(["abcd"], replacement=b"***")).redact(
            RedactionRequest(b"xabcdx")
        )
        == b"x***x"
    )


def test_truncated_capture_redacts_a_trailing_partial_secret() -> None:
    redactor = SecretRedactor(SecretRedactorConfiguration(["hunter22"]))
    assert redactor.redact(RedactionRequest(b"token=hunt", truncated=True)) == b"token=[REDACTED]"
    assert redactor.redact(RedactionRequest(b"token=hunt")) == b"token=hunt"
    redacted = redactor.redact_result(result(b"ok hunter22 then hunte", truncated=True))
    assert redacted.stdout == b"ok [REDACTED] then [REDACTED]"
    assert redacted.stdout_truncated


def test_redactor_configuration_is_validated() -> None:
    with pytest.raises(ValueError, match="at least one"):
        SecretRedactor(SecretRedactorConfiguration([]))
    with pytest.raises(ValueError, match="at least 4 bytes"):
        SecretRedactor(SecretRedactorConfiguration(["abc"]))
    with pytest.raises(TypeError, match="str or bytes"):
        SecretRedactor(SecretRedactorConfiguration([1234]))  # pyrefly: ignore[bad-argument-type]
    with pytest.raises(TypeError, match="replacement"):
        SecretRedactor(SecretRedactorConfiguration(["abcd"], replacement="x"))  # pyrefly: ignore[bad-argument-type]
    with pytest.raises(ValueError, match="empty string"):
        RegexRedactor(RegexRedactorConfiguration([rb"a*"], max_match=8))
    with pytest.raises(ValueError, match="max_match"):
        RegexRedactor(RegexRedactorConfiguration([rb"a+"], max_match=0))
    with pytest.raises(TypeError, match="byte patterns"):
        RegexRedactor(RegexRedactorConfiguration([re.compile("text")], max_match=4))  # pyrefly: ignore[bad-argument-type]


def test_regex_redactor_merges_overlapping_matches() -> None:
    redactor = RegexRedactor(
        RegexRedactorConfiguration(
            [rb"AKIA[0-9A-Z]{16}", re.compile(rb"Bearer [\w.-]+"), rb"[0-9A-Z]{12}"],
            max_match=128,
        )
    )
    data = b"key AKIAABCDEFGHIJKLMNOP auth: Bearer abc.def-1 end"
    assert redactor.redact(RedactionRequest(data)) == b"key [REDACTED] auth: [REDACTED] end"


async def _chunks(parts: Iterable[tuple[str, bytes]]) -> AsyncGenerator[OutputChunk, None]:
    for stream, data in parts:
        yield OutputChunk(stream, data)  # pyrefly: ignore[bad-argument-type]


async def _collect(redactor: SecretRedactor, parts: list[tuple[str, bytes]]) -> dict[str, bytes]:
    joined = {"stdout": b"", "stderr": b""}
    async for chunk in redactor.redact_output(OutputRedactionRequest(_chunks(parts))):
        joined[chunk.stream] += chunk.data
    return joined


@given(
    st.lists(
        st.tuples(
            st.sampled_from(["stdout", "stderr"]),
            st.lists(st.sampled_from([*SECRETS, "x", "hunter2", "s3cr", " ", "\n"]), max_size=8),
        ),
        max_size=12,
    ),
    st.integers(1, 7),
)
def test_streamed_redaction_matches_whole_output_redaction(
    pieces: list[tuple[str, list[str]]], size: int
) -> None:
    redactor = SecretRedactor(SecretRedactorConfiguration(SECRETS))
    parts: list[tuple[str, bytes]] = []
    whole = {"stdout": b"", "stderr": b""}
    for stream, words in pieces:
        data = "".join(words).encode()
        whole[stream] += data
        parts += [(stream, data[i : i + size]) for i in range(0, len(data), size)]
    streamed = asyncio.run(_collect(redactor, parts))
    assert streamed == {
        name: redactor.redact(RedactionRequest(data)) for name, data in whole.items()
    }
    for secret in SECRETS:
        assert secret.encode() not in streamed["stdout"] + b"|" + streamed["stderr"]


def test_redacted_stream_from_a_real_execution() -> None:
    async def check() -> None:
        redactor = SecretRedactor(SecretRedactorConfiguration(["hunter22"]))
        session = FakeSession()
        async with (
            Sandbox(SandboxConfiguration(backend=FakeBackend(session))) as sandbox,
            await sandbox.create(SandboxCreateRequest(policy=SandboxPolicy())) as instance,
        ):
            handle = await instance.start(
                request(
                    "import sys\nfor part in (b'pw=hun', b'ter22', b' ok'):\n"
                    "    sys.stdout.buffer.write(part); sys.stdout.flush()"
                )
            )
            data = b"".join(
                [
                    chunk.data
                    async for chunk in redactor.redact_output(
                        OutputRedactionRequest(handle.output())
                    )
                ]
            )
            assert data == b"pw=[REDACTED] ok"
            assert redactor.redact_result(await handle.wait()).stdout == data

    asyncio.run(check())


class Failing(EventSink):
    def emit(self, event: SandboxEvent) -> None:
        raise RuntimeError("sink down")


def test_recording_fan_out_and_redacting_sinks() -> None:
    recorder = RecordingEventSink(RecordingEventSinkConfiguration(capacity=2))
    other = RecordingEventSink()
    fan_out = FanOutEventSink(
        FanOutEventSinkConfiguration(
            (
                Failing(),
                recorder,
                RedactingEventSink(
                    RedactingEventSinkConfiguration(
                        other, SecretRedactor(SecretRedactorConfiguration(["tenant-7"]))
                    )
                ),
            )
        )
    )
    for index in range(3):
        with pytest.raises(RuntimeError, match="sink down"):
            fan_out.emit(event(EventKind.ARTIFACT_PUBLISHED, key=f"tenant-7/{index}", size=index))
    assert [item.detail["size"] for item in recorder.events] == [1, 2]
    assert recorder.evicted == 1
    assert [item.detail["key"] for item in other.events] == [f"[REDACTED]/{i}" for i in range(3)]
    recorder.clear()
    assert (recorder.events, recorder.evicted) == ((), 0)
    with pytest.raises(ValueError, match="capacity"):
        RecordingEventSink(RecordingEventSinkConfiguration(0))
    with pytest.raises(TypeError):
        FanOutEventSink(FanOutEventSinkConfiguration(()))
    with pytest.raises(TypeError, match="sequence"):
        FanOutEventSinkConfiguration(recorder)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="FanOutEventSinkConfiguration"):
        FanOutEventSink(recorder)  # type: ignore[arg-type]


def test_audit_log_records_a_sandbox_lifecycle_and_continues_its_chain(tmp_path: Path) -> None:
    path = tmp_path / "audit.jsonl"

    async def check() -> None:
        async with (
            AuditLogEventSink(AuditLogConfiguration(path, key=KEY)) as audit,
            Sandbox(
                SandboxConfiguration(backend=FakeBackend(FakeSession()), event_sink=audit)
            ) as sandbox,
            await sandbox.create(SandboxCreateRequest(policy=SandboxPolicy())) as instance,
        ):
            await instance.run(request("print('secret output')"))
        first = await verify_audit_log(AuditLogVerification(path, key=KEY))
        assert (first.records, first.events, first.dropped) == (4, 4, 0)
        async with AuditLogEventSink(AuditLogConfiguration(path, key=KEY)) as audit:
            audit.emit(event())
        second = await verify_audit_log(AuditLogVerification(path, key=KEY))
        assert second.records == 5
        records = [json.loads(line) for line in path.read_text().splitlines()]
        assert [record["kind"] for record in records] == [
            "sandbox.created",
            "execution.started",
            "execution.finished",
            "sandbox.closed",
            "sandbox.created",
        ]
        assert records[4]["prev"] == first.last_digest
        assert "secret output" not in path.read_text()
        with pytest.raises(AuditLogError, match="digest"):
            await verify_audit_log(AuditLogVerification(path, key=b"x" * 32))
        with pytest.raises(AuditLogError, match="digest"):
            await verify_audit_log(AuditLogVerification(path))

    asyncio.run(check())


@pytest.mark.parametrize("tamper", ["edit", "reorder", "remove", "torn", "garbage"])
def test_audit_log_detects_tampering(tmp_path: Path, tamper: str) -> None:
    path = tmp_path / "audit.jsonl"

    async def write() -> None:
        async with AuditLogEventSink(AuditLogConfiguration(path, fsync=False)) as audit:
            for index in range(4):
                audit.emit(event(EventKind.EXECUTION_FINISHED, exit_code=index))

    asyncio.run(write())
    lines = path.read_bytes().splitlines(keepends=True)
    if tamper == "edit":
        lines[1] = lines[1].replace(b'"exit_code":1', b'"exit_code":0')
    elif tamper == "reorder":
        lines[1], lines[2] = lines[2], lines[1]
    elif tamper == "remove":
        del lines[1]
    elif tamper == "torn":
        lines[-1] = lines[-1][:-5]
    else:
        lines[2] = b"not json\n"
    path.write_bytes(b"".join(lines))
    with pytest.raises(AuditLogError):
        asyncio.run(verify_audit_log(AuditLogVerification(path)))

    async def reopen() -> None:
        async with AuditLogEventSink(AuditLogConfiguration(path)):
            pass

    with pytest.raises(AuditLogError):
        asyncio.run(reopen())


def test_audit_log_records_dropped_events_as_a_gap(tmp_path: Path) -> None:
    path = tmp_path / "audit.jsonl"

    async def check() -> None:
        async with AuditLogEventSink(
            AuditLogConfiguration(path, max_queued=2, fsync=False)
        ) as audit:
            for _ in range(5):
                audit.emit(event())
            assert audit.dropped == 3
        summary = await verify_audit_log(AuditLogVerification(path))
        assert (summary.records, summary.events, summary.dropped) == (3, 2, 3)
        assert json.loads(path.read_text().splitlines()[0]) | {"digest": None} == {
            "seq": 1,
            "prev": "0" * 64,
            "kind": "audit.gap",
            "dropped": 3,
            "digest": None,
        }

    asyncio.run(check())


def test_audit_log_write_failure_and_state_are_reported(tmp_path: Path) -> None:
    async def write_into_missing_directory(audit: AuditLogEventSink) -> None:
        async with audit:
            audit.emit(event())
            await asyncio.sleep(0.2)
            with pytest.raises(AuditLogError, match="writer failed"):
                audit.emit(event())

    async def check() -> None:
        audit = AuditLogEventSink(AuditLogConfiguration(tmp_path / "missing" / "audit.jsonl"))
        with pytest.raises(SandboxStateError):
            audit.emit(event())
        with pytest.raises(AuditLogError, match="could not be written"):
            await write_into_missing_directory(audit)
        with pytest.raises(SandboxStateError):
            await audit.__aenter__()
        with pytest.raises(AuditLogError, match="cannot be read"):
            await verify_audit_log(AuditLogVerification(tmp_path))
        assert (
            await verify_audit_log(AuditLogVerification(tmp_path / "missing.jsonl"))
        ).records == 0

    asyncio.run(check())
    with pytest.raises(ValueError, match="32 bytes"):
        AuditLogEventSink(AuditLogConfiguration(tmp_path / "a", key=b"short"))
    with pytest.raises(ValueError, match="max_queued"):
        AuditLogEventSink(AuditLogConfiguration(tmp_path / "a", max_queued=0))


def test_diagnostics_report_runtime_state_without_workload_data() -> None:
    async def check() -> None:
        sandbox = Sandbox(SandboxConfiguration(backend=FakeBackend(FakeSession())))
        async with sandbox:
            empty = sandbox.diagnostics()
            assert (empty.state, empty.backend, empty.instances) == ("open", "FakeBackend", ())
            async with await sandbox.create(
                SandboxCreateRequest(policy=SandboxPolicy())
            ) as instance:
                handle = await instance.start(request("import time; time.sleep(30)"))
                report = sandbox.diagnostics()
                assert report.healthy
                (item,) = report.instances
                assert (item.sandbox_id, item.backend, item.state) == (
                    instance.sandbox_id,
                    "fake",
                    "ready",
                )
                assert item.active_executions == 1
                assert "sleep" not in repr(report)
                await handle.cancel(CancellationRequest())
        final = sandbox.diagnostics()
        assert (final.state, final.instances, final.healthy) == ("closed", (), True)

    asyncio.run(check())


class _OverlongRedactor(Redactor):
    """Reports spans longer than its declared ``max_match``."""

    @property
    def max_match(self) -> int:
        return 2

    def spans(self, request: RedactionRequest, /) -> Iterable[tuple[int, int]]:
        data = request.data
        truncated = request.truncated
        del truncated
        return [(0, len(data))]


def test_check_redactor_accepts_built_in_redactors() -> None:
    async def scenario() -> None:
        await check_redactor(
            RedactorCheck(
                SecretRedactor(SecretRedactorConfiguration(SECRETS)),
                [b"x hunter22 y abcd", b"s3cr3t-token"],
            )
        )
        await check_redactor(
            RedactorCheck(
                RegexRedactor(
                    RegexRedactorConfiguration([re.compile(rb"key-[0-9]{4}")], max_match=8)
                ),
                [b"a key-1234 b key-5678"],
            )
        )

    asyncio.run(scenario())


def test_check_redactor_rejects_contract_violations() -> None:
    with pytest.raises(ConformanceError, match="overlong"):
        asyncio.run(check_redactor(RedactorCheck(_OverlongRedactor(), [b"abcdef"])))
    with pytest.raises(ConformanceError, match="no span"):
        asyncio.run(
            check_redactor(
                RedactorCheck(
                    SecretRedactor(SecretRedactorConfiguration(SECRETS)), [b"nothing here"]
                )
            )
        )
    with pytest.raises(TypeError, match="Redactor"):
        asyncio.run(check_redactor(RedactorCheck(object(), [b"x"])))  # pyrefly: ignore[bad-argument-type]
    with pytest.raises(ValueError, match="sample"):
        asyncio.run(
            check_redactor(RedactorCheck(SecretRedactor(SecretRedactorConfiguration(SECRETS)), []))
        )


def test_observability_configurations_hide_secrets_and_check_types(tmp_path: Path) -> None:
    secrets = SecretRedactorConfiguration(["hunter22", b"hunter22", "s3cr3t-token"])
    assert secrets.secrets == (b"hunter22", b"s3cr3t-token")
    assert "hunter22" not in repr(secrets)
    audit = AuditLogConfiguration(str(tmp_path / "a.jsonl"), key=KEY)
    assert audit.path == tmp_path / "a.jsonl"
    assert repr(KEY) not in repr(audit)
    assert repr(KEY) not in repr(AuditLogVerification(tmp_path, key=KEY))
    assert "data" not in repr(RedactionRequest(b"hunter22"))
    with pytest.raises(TypeError, match="iterable"):
        SecretRedactorConfiguration("hunter22")
    with pytest.raises(TypeError, match="bytes"):
        RedactionRequest("text")  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="bool"):
        RedactionRequest(b"x", truncated=1)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="SecretRedactorConfiguration"):
        SecretRedactor(["hunter22"])  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="AuditLogConfiguration"):
        AuditLogEventSink(tmp_path)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="RedactionRequest"):
        SecretRedactor(secrets).redact(b"hunter22")  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="AuditLogVerification"):
        asyncio.run(verify_audit_log(tmp_path))  # type: ignore[arg-type]
