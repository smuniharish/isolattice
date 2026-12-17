"""S3ArtifactStore contract tests against an in-memory aiobotocore-shaped client.

These tests prove request shapes, conditional writes, bounded reads and cleanup.
They do not prove compatibility with a real S3 server; the live RustFS test does.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from botocore.exceptions import ClientError
from hypothesis import given, settings
from hypothesis import strategies as st

from isolattice import (
    ArtifactDeletionRequest,
    ArtifactExistenceRequest,
    ArtifactFetch,
    ArtifactKind,
    ArtifactManifest,
    ArtifactPublication,
    S3ArtifactStoreConfiguration,
    SandboxArtifactError,
)
from isolattice.s3 import S3ArtifactStore, S3Credentials
from isolattice.testing import ArtifactStoreCheck, check_artifact_store

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, AsyncIterator

_MIB = 1024 * 1024


def _error(code: str, operation: str = "Operation") -> ClientError:
    return ClientError({"Error": {"Code": code, "Message": code}}, operation)


class FakeBody:
    def __init__(self, data: bytes) -> None:
        self.data = data
        self.closed = False

    async def __aenter__(self) -> FakeBody:
        return self

    async def __aexit__(self, *_: object) -> None:
        self.closed = True

    async def iter_chunks(self, size: int) -> AsyncIterator[bytes]:
        for start in range(0, len(self.data), size):
            yield self.data[start : start + size]


class FakeS3:
    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.uploads: dict[str, dict[int, bytes]] = {}
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.bodies: list[FakeBody] = []
        self.fail: dict[str, Exception] = {}
        self.client_arguments: list[dict[str, object]] = []
        self.declared_length: int | None = None

    def _call(self, name: str, arguments: dict[str, Any]) -> None:
        self.calls.append((name, arguments))
        if name in self.fail:
            raise self.fail.pop(name)

    async def put_object(self, **arguments: Any) -> dict[str, object]:
        self._call("put_object", arguments)
        key = arguments["Key"]
        if arguments.get("IfNoneMatch") == "*" and key in self.objects:
            raise _error("PreconditionFailed", "PutObject")
        self.objects[key] = bytes(arguments["Body"])
        return {}

    async def create_multipart_upload(self, **arguments: Any) -> dict[str, object]:
        self._call("create_multipart_upload", arguments)
        upload_id = f"upload-{len(self.uploads)}"
        self.uploads[upload_id] = {}
        return {"UploadId": upload_id}

    async def upload_part(self, **arguments: Any) -> dict[str, object]:
        self._call("upload_part", arguments)
        self.uploads[arguments["UploadId"]][arguments["PartNumber"]] = bytes(arguments["Body"])
        return {"ETag": f'"{arguments["PartNumber"]}"'}

    async def complete_multipart_upload(self, **arguments: Any) -> dict[str, object]:
        self._call("complete_multipart_upload", arguments)
        key = arguments["Key"]
        if arguments.get("IfNoneMatch") == "*" and key in self.objects:
            raise _error("PreconditionFailed", "CompleteMultipartUpload")
        parts = self.uploads.pop(arguments["UploadId"])
        numbers = [part["PartNumber"] for part in arguments["MultipartUpload"]["Parts"]]
        assert numbers == sorted(parts)
        self.objects[key] = b"".join(parts[number] for number in numbers)
        return {}

    async def abort_multipart_upload(self, **arguments: Any) -> dict[str, object]:
        self._call("abort_multipart_upload", arguments)
        self.uploads.pop(arguments["UploadId"], None)
        return {}

    async def get_object(self, **arguments: Any) -> dict[str, object]:
        self._call("get_object", arguments)
        key = arguments["Key"]
        if key not in self.objects:
            raise _error("NoSuchKey", "GetObject")
        body = FakeBody(self.objects[key])
        self.bodies.append(body)
        length = len(body.data) if self.declared_length is None else self.declared_length
        etag = f'"{hashlib.sha256(body.data).hexdigest()}"'
        return {"ContentLength": length, "Body": body, "ETag": etag}

    async def head_object(self, **arguments: Any) -> dict[str, object]:
        self._call("head_object", arguments)
        if arguments["Key"] not in self.objects:
            raise _error("404", "HeadObject")
        return {}

    async def delete_object(self, **arguments: Any) -> dict[str, object]:
        self._call("delete_object", arguments)
        key = arguments["Key"]
        if "IfMatch" in arguments:
            data = self.objects.get(key)
            etag = None if data is None else f'"{hashlib.sha256(data).hexdigest()}"'
            if arguments["IfMatch"] != etag:
                raise _error("PreconditionFailed", "DeleteObject")
        self.objects.pop(key, None)
        return {}


class FakeSession:
    def __init__(self, server: FakeS3) -> None:
        self.server = server

    @asynccontextmanager
    async def _client(self, service: str, **arguments: object) -> AsyncGenerator[FakeS3]:
        assert service == "s3"
        self.server.client_arguments.append(arguments)
        yield self.server

    def create_client(self, service: str, **arguments: object) -> Any:
        return self._client(service, **arguments)


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch) -> FakeS3:
    import aiobotocore.session

    fake = FakeS3()
    monkeypatch.setattr(aiobotocore.session, "get_session", lambda: FakeSession(fake))
    return fake


def _manifest(key: str, payload: bytes) -> ArtifactManifest:
    return ArtifactManifest(
        kind=ArtifactKind.WORKSPACE_SNAPSHOT,
        backend="fake",
        format="tar",
        archive=key,
        sha256=hashlib.sha256(payload).hexdigest(),
        size=len(payload),
        created_at="2000-01-01T00:00:00+00:00",
    )


def _archive(tmp_path: Path, payload: bytes) -> Path:
    path = tmp_path / "archive"
    path.write_bytes(payload)
    return path


def _archive_names(server: FakeS3, key: str) -> list[str]:
    return [name for name in server.objects if name.startswith(f"{key}/.isolattice/")]


def _published_archive(server: FakeS3, key: str) -> str:
    record = json.loads(server.objects[f"{key}.manifest.json"])
    return f"{key}/.isolattice/{record['_isolattice_generation']}"


def test_credentials_validate_and_hide_secrets() -> None:
    credentials = S3Credentials("AKID", "secret-value", "token-value")
    assert "secret-value" not in repr(credentials)
    assert "token-value" not in repr(credentials)
    with pytest.raises(ValueError, match="access_key_id"):
        S3Credentials("", "secret")
    with pytest.raises(ValueError, match="secret_access_key"):
        S3Credentials("AKID", "")
    with pytest.raises(ValueError, match="session_token"):
        S3Credentials("AKID", "secret", "")


def test_constructor_validates_arguments() -> None:
    with pytest.raises(ValueError, match="bucket"):
        S3ArtifactStore(S3ArtifactStoreConfiguration(bucket=""))
    with pytest.raises(ValueError, match="bucket"):
        S3ArtifactStore(S3ArtifactStoreConfiguration(bucket="a/b"))
    with pytest.raises(TypeError, match="prefix"):
        S3ArtifactStore(S3ArtifactStoreConfiguration(bucket="b", prefix=1))  # pyrefly: ignore[bad-argument-type]
    with pytest.raises(ValueError, match="key"):
        S3ArtifactStore(S3ArtifactStoreConfiguration(bucket="b", prefix="../x"))
    with pytest.raises(TypeError, match="credentials"):
        S3ArtifactStore(S3ArtifactStoreConfiguration(bucket="b", credentials=("a", "b")))  # pyrefly: ignore[bad-argument-type]
    with pytest.raises(ValueError, match="part_size"):
        S3ArtifactStore(S3ArtifactStoreConfiguration(bucket="b", part_size=_MIB))
    with pytest.raises(ValueError, match="part_size"):
        S3ArtifactStore(S3ArtifactStoreConfiguration(bucket="b", part_size=True))
    for timeout in (0, -1, float("inf"), True):
        with pytest.raises((TypeError, ValueError), match="cleanup_timeout"):
            S3ArtifactStore(S3ArtifactStoreConfiguration(bucket="b", cleanup_timeout=timeout))
    for option in ("endpoint_url", "region_name", "aws_access_key_id", "service_name"):
        with pytest.raises(ValueError, match="client_options"):
            S3ArtifactStore(S3ArtifactStoreConfiguration(bucket="b", client_options={option: "x"}))
    store = S3ArtifactStore(S3ArtifactStoreConfiguration(bucket="b", prefix="team/a/"))
    assert (store.bucket, store.prefix) == ("b", "team/a/")
    assert (
        S3ArtifactStore(S3ArtifactStoreConfiguration(bucket="b", prefix="team")).prefix == "team/"
    )
    assert S3ArtifactStore(S3ArtifactStoreConfiguration(bucket="b")).prefix == ""


def test_store_passes_the_conformance_check(server: FakeS3, tmp_path: Path) -> None:
    store = S3ArtifactStore(
        S3ArtifactStoreConfiguration(
            bucket="artifacts",
            prefix="ci",
            endpoint_url="http://127.0.0.1:9000",
            region_name="us-east-1",
            credentials=S3Credentials("AKID", "secret", "token"),
            client_options={"verify": False},
        )
    )
    asyncio.run(check_artifact_store(ArtifactStoreCheck(store, tmp_path)))
    assert server.objects == {}
    assert server.client_arguments[0] == {
        "verify": False,
        "endpoint_url": "http://127.0.0.1:9000",
        "region_name": "us-east-1",
        "aws_access_key_id": "AKID",
        "aws_secret_access_key": "secret",
        "aws_session_token": "token",
    }
    puts = [arguments for name, arguments in server.calls if name == "put_object"]
    assert puts
    assert all(arguments["IfNoneMatch"] == "*" for arguments in puts)
    assert all(arguments["Key"].startswith("ci/") for arguments in puts)
    assert server.bodies
    assert all(body.closed for body in server.bodies)


def test_delete_missing_key_does_not_remove_an_in_progress_publication(
    server: FakeS3, tmp_path: Path
) -> None:
    store = S3ArtifactStore(S3ArtifactStoreConfiguration(bucket="b"))
    payload = b"payload"
    archive = _archive(tmp_path, payload)

    async def check() -> None:
        published_archive = asyncio.Event()
        resume = asyncio.Event()
        original_put = server.put_object

        async def pause_publication(**arguments: Any) -> dict[str, object]:
            result = await original_put(**arguments)
            if arguments["Key"].startswith("race/.isolattice/"):
                published_archive.set()
                await resume.wait()
            return result

        server.put_object = pause_publication
        publishing = asyncio.create_task(
            store.publish(ArtifactPublication("race", archive, _manifest("race", payload)))
        )
        try:
            await asyncio.wait_for(published_archive.wait(), timeout=2)
            assert not await store.delete(ArtifactDeletionRequest("race"))
        finally:
            resume.set()
            await publishing
        destination = tmp_path / "fetched"
        assert await store.fetch(
            ArtifactFetch("race", destination, max_bytes=len(payload))
        ) == _manifest("race", payload)
        assert destination.read_bytes() == payload

    asyncio.run(check())


def test_stale_delete_cannot_remove_a_republished_artifact(server: FakeS3, tmp_path: Path) -> None:
    first = S3ArtifactStore(S3ArtifactStoreConfiguration(bucket="b"))
    second = S3ArtifactStore(S3ArtifactStoreConfiguration(bucket="b"))
    payload = b"same bytes"
    archive = _archive(tmp_path, payload)

    async def check() -> None:
        manifest = _manifest("race", payload)
        await first.publish(ArtifactPublication("race", archive, manifest))
        deletion_started = asyncio.Event()
        resume_deletion = asyncio.Event()
        original_delete = server.delete_object
        paused = False

        async def pause_first_delete(**arguments: Any) -> dict[str, object]:
            nonlocal paused
            if arguments["Key"] == "race.manifest.json" and not paused:
                paused = True
                deletion_started.set()
                await resume_deletion.wait()
            return await original_delete(**arguments)

        server.delete_object = pause_first_delete
        stale = asyncio.create_task(first.delete(ArtifactDeletionRequest("race")))
        try:
            await asyncio.wait_for(deletion_started.wait(), timeout=2)
            assert await second.delete(ArtifactDeletionRequest("race"))
            await second.publish(ArtifactPublication("race", archive, manifest))
        finally:
            resume_deletion.set()
        with pytest.raises(SandboxArtifactError, match="changed during deletion"):
            await stale
        destination = tmp_path / "fetched"
        assert (
            await second.fetch(ArtifactFetch("race", destination, max_bytes=len(payload)))
            == manifest
        )
        assert destination.read_bytes() == payload

    asyncio.run(check())


@pytest.mark.parametrize("cancelled", [False, True])
def test_ambiguous_manifest_response_never_deletes_the_published_archive(
    server: FakeS3, tmp_path: Path, cancelled: bool
) -> None:
    store = S3ArtifactStore(S3ArtifactStoreConfiguration(bucket="b"))
    payload = b"payload"
    archive = _archive(tmp_path, payload)
    failure: BaseException = asyncio.CancelledError() if cancelled else OSError("response lost")

    async def check() -> None:
        original_put = server.put_object

        async def store_then_disconnect(**arguments: Any) -> dict[str, object]:
            result = await original_put(**arguments)
            if arguments["Key"] == "k.manifest.json":
                raise failure
            return result

        server.put_object = store_then_disconnect
        with pytest.raises(BaseExceptionGroup) as caught:
            await store.publish(ArtifactPublication("k", archive, _manifest("k", payload)))
        primary, uncertainty = caught.value.exceptions
        if cancelled:
            assert primary is failure
        else:
            assert isinstance(primary, SandboxArtifactError)
            assert primary.__cause__ is failure
        assert isinstance(uncertainty, SandboxArtifactError)
        assert "outcome is unknown" in str(uncertainty)
        destination = tmp_path / "fetched"
        assert await store.fetch(
            ArtifactFetch("k", destination, max_bytes=len(payload))
        ) == _manifest("k", payload)
        assert destination.read_bytes() == payload

    asyncio.run(check())


def test_manifest_conflict_after_acceptance_keeps_the_published_archive(
    server: FakeS3, tmp_path: Path
) -> None:
    store = S3ArtifactStore(S3ArtifactStoreConfiguration(bucket="b"))
    payload = b"payload"
    archive = _archive(tmp_path, payload)

    async def check() -> None:
        original_put = server.put_object

        async def accept_then_report_conflict(**arguments: Any) -> dict[str, object]:
            result = await original_put(**arguments)
            if arguments["Key"] == "k.manifest.json":
                raise _error("PreconditionFailed")
            return result

        server.put_object = accept_then_report_conflict
        manifest = _manifest("k", payload)
        await store.publish(ArtifactPublication("k", archive, manifest))
        destination = tmp_path / "fetched"
        assert (
            await store.fetch(ArtifactFetch("k", destination, max_bytes=len(payload))) == manifest
        )
        assert destination.read_bytes() == payload

    asyncio.run(check())


def test_manifest_conflict_with_unreadable_record_retains_the_candidate(
    server: FakeS3, tmp_path: Path
) -> None:
    store = S3ArtifactStore(S3ArtifactStoreConfiguration(bucket="b"))
    payload = b"payload"
    archive = _archive(tmp_path, payload)
    server.objects["k.manifest.json"] = _manifest("k", b"existing").to_json()
    server.fail["get_object"] = _error("AccessDenied")

    with pytest.raises(ExceptionGroup, match="outcome is unknown") as caught:
        asyncio.run(store.publish(ArtifactPublication("k", archive, _manifest("k", payload))))
    assert isinstance(caught.value.exceptions[0], SandboxArtifactError)
    assert "already exists" in str(caught.value.exceptions[0])
    assert isinstance(caught.value.exceptions[1], SandboxArtifactError)
    assert _code_for_test(caught.value.exceptions[1].__cause__) == "AccessDenied"
    assert len(_archive_names(server, "k")) == 1


def test_late_rollback_cannot_remove_a_republished_generation(
    server: FakeS3, tmp_path: Path
) -> None:
    first = S3ArtifactStore(S3ArtifactStoreConfiguration(bucket="b"))
    losing = S3ArtifactStore(S3ArtifactStoreConfiguration(bucket="b", cleanup_timeout=0.05))
    payload = b"same bytes"
    archive = _archive(tmp_path, payload)

    async def check() -> None:
        manifest = _manifest("race", payload)
        await first.publish(ArtifactPublication("race", archive, manifest))
        initial_archive = _published_archive(server, "race")
        cleanup_started = asyncio.Event()
        release_cleanup = asyncio.Event()
        cleanup_finished = asyncio.Event()
        original_delete = server.delete_object

        async def delay_loser_cleanup(**arguments: Any) -> dict[str, object]:
            name = arguments["Key"]
            if name.startswith("race/.isolattice/") and name != initial_archive:
                cleanup_started.set()
                try:
                    await release_cleanup.wait()
                    return await original_delete(**arguments)
                finally:
                    cleanup_finished.set()
            return await original_delete(**arguments)

        server.delete_object = delay_loser_cleanup
        loser = asyncio.create_task(losing.publish(ArtifactPublication("race", archive, manifest)))
        try:
            await asyncio.wait_for(cleanup_started.wait(), timeout=2)
            with pytest.raises(ExceptionGroup) as caught:
                await asyncio.wait_for(loser, timeout=2)
            assert "timed out" in str(caught.value.exceptions[1])
            assert await first.delete(ArtifactDeletionRequest("race"))
            await first.publish(ArtifactPublication("race", archive, manifest))
            assert _published_archive(server, "race") != initial_archive
        finally:
            release_cleanup.set()
        await asyncio.wait_for(cleanup_finished.wait(), timeout=2)
        destination = tmp_path / "new-generation"
        assert (
            await first.fetch(ArtifactFetch("race", destination, max_bytes=len(payload)))
            == manifest
        )
        assert destination.read_bytes() == payload

    asyncio.run(check())


def test_delete_rejects_missing_etag_without_touching_objects(
    server: FakeS3, tmp_path: Path
) -> None:
    store = S3ArtifactStore(S3ArtifactStoreConfiguration(bucket="b"))
    payload = b"payload"

    async def check() -> None:
        await store.publish(
            ArtifactPublication("k", _archive(tmp_path, payload), _manifest("k", payload))
        )
        original_get = server.get_object
        before = dict(server.objects)

        async def omit_etag(**arguments: Any) -> dict[str, object]:
            response = await original_get(**arguments)
            response.pop("ETag", None)
            return response

        server.get_object = omit_etag
        with pytest.raises(SandboxArtifactError, match="without a manifest ETag"):
            await store.delete(ArtifactDeletionRequest("k"))
        assert server.objects == before

    asyncio.run(check())


def test_ambiguous_delete_retains_archive_and_does_not_affect_republication(
    server: FakeS3, tmp_path: Path
) -> None:
    store = S3ArtifactStore(S3ArtifactStoreConfiguration(bucket="b"))
    payload = b"payload"
    archive = _archive(tmp_path, payload)

    async def check() -> None:
        manifest = _manifest("k", payload)
        await store.publish(ArtifactPublication("k", archive, manifest))
        old_archive = _published_archive(server, "k")
        original_delete = server.delete_object

        async def delete_then_disconnect(**arguments: Any) -> dict[str, object]:
            result = await original_delete(**arguments)
            if arguments["Key"] == "k.manifest.json":
                raise OSError("response lost")
            return result

        server.delete_object = delete_then_disconnect
        with pytest.raises(SandboxArtifactError, match="deletion outcome is unknown") as caught:
            await store.delete(ArtifactDeletionRequest("k"))
        assert isinstance(caught.value.__cause__, OSError)
        assert old_archive in server.objects
        assert "k.manifest.json" not in server.objects
        server.delete_object = original_delete
        await store.publish(ArtifactPublication("k", archive, manifest))
        assert _published_archive(server, "k") != old_archive
        destination = tmp_path / "fetched"
        assert (
            await store.fetch(ArtifactFetch("k", destination, max_bytes=len(payload))) == manifest
        )
        assert destination.read_bytes() == payload

    asyncio.run(check())


def test_archive_cleanup_failure_identifies_the_unconfirmed_generation(
    server: FakeS3, tmp_path: Path
) -> None:
    store = S3ArtifactStore(S3ArtifactStoreConfiguration(bucket="b"))
    payload = b"payload"

    async def check() -> None:
        await store.publish(
            ArtifactPublication("k", _archive(tmp_path, payload), _manifest("k", payload))
        )
        archive_name = _published_archive(server, "k")
        original_delete = server.delete_object
        failure = _error("AccessDenied")

        async def fail_archive_cleanup(**arguments: Any) -> dict[str, object]:
            if arguments["Key"] == archive_name:
                raise failure
            return await original_delete(**arguments)

        server.delete_object = fail_archive_cleanup
        with pytest.raises(SandboxArtifactError, match=r"cleanup.*unconfirmed") as caught:
            await store.delete(ArtifactDeletionRequest("k"))
        assert archive_name in str(caught.value)
        assert caught.value.__cause__ is failure
        assert "k.manifest.json" not in server.objects
        assert archive_name in server.objects

    asyncio.run(check())


def test_invalid_storage_generation_is_rejected_without_deletion(
    server: FakeS3, tmp_path: Path
) -> None:
    store = S3ArtifactStore(S3ArtifactStoreConfiguration(bucket="b"))
    payload = b"payload"

    async def check() -> None:
        await store.publish(
            ArtifactPublication("k", _archive(tmp_path, payload), _manifest("k", payload))
        )
        record = json.loads(server.objects["k.manifest.json"])
        record["_isolattice_generation"] = "../other-key"
        server.objects["k.manifest.json"] = json.dumps(record).encode()
        before = dict(server.objects)
        with pytest.raises(SandboxArtifactError, match="manifest is malformed"):
            await store.fetch(ArtifactFetch("k", tmp_path / "out", max_bytes=len(payload)))
        with pytest.raises(SandboxArtifactError, match="manifest is malformed"):
            await store.delete(ArtifactDeletionRequest("k"))
        assert server.objects == before

    asyncio.run(check())


def test_static_credentials_without_a_session_token(server: FakeS3, tmp_path: Path) -> None:
    store = S3ArtifactStore(
        S3ArtifactStoreConfiguration(
            bucket="artifacts", credentials=S3Credentials("AKID", "secret")
        )
    )
    payload = b"data"
    asyncio.run(
        store.publish(
            ArtifactPublication("k", _archive(tmp_path, payload), _manifest("k", payload))
        )
    )
    assert len(server.client_arguments) == 2
    for arguments in server.client_arguments:
        assert arguments["aws_access_key_id"] == "AKID"
        assert arguments["aws_secret_access_key"] == "secret"
    assert vars(server.client_arguments[1]["config"])["retries"] == {"total_max_attempts": 1}
    assert set(server.objects) == {_published_archive(server, "k"), "k.manifest.json"}


def test_manifest_publication_disables_sdk_retries_without_losing_client_options(
    server: FakeS3, tmp_path: Path
) -> None:
    from aiobotocore.config import AioConfig

    config = AioConfig(connect_timeout=5, retries={"total_max_attempts": 4})
    store = S3ArtifactStore(
        S3ArtifactStoreConfiguration(bucket="b", client_options={"config": config})
    )
    payload = b"data"
    asyncio.run(
        store.publish(
            ArtifactPublication("k", _archive(tmp_path, payload), _manifest("k", payload))
        )
    )
    archive_config = server.client_arguments[0]["config"]
    manifest_config = server.client_arguments[1]["config"]
    assert isinstance(archive_config, AioConfig)
    assert isinstance(manifest_config, AioConfig)
    assert vars(archive_config)["retries"] == {"total_max_attempts": 4}
    assert vars(manifest_config)["retries"] == {"total_max_attempts": 1}
    assert vars(manifest_config)["connect_timeout"] == 5


@settings(max_examples=25, deadline=None)
@given(extra=st.integers(min_value=1, max_value=3 * _MIB))
def test_large_archives_use_bounded_multipart_uploads(extra: int) -> None:
    import tempfile

    payload = bytes(range(256)) * ((5 * _MIB + extra) // 256 + 1)
    server = FakeS3()

    async def check(root: Path) -> None:
        import aiobotocore.session

        original = aiobotocore.session.get_session
        aiobotocore.session.get_session = lambda: FakeSession(server)  # pyrefly: ignore[bad-assignment]
        try:
            store = S3ArtifactStore(S3ArtifactStoreConfiguration(bucket="b", part_size=5 * _MIB))
            await store.publish(
                ArtifactPublication("big", _archive(root, payload), _manifest("big", payload))
            )
            destination = root / "fetched"
            await store.fetch(ArtifactFetch("big", destination, max_bytes=len(payload)))
            assert destination.read_bytes() == payload
        finally:
            aiobotocore.session.get_session = original

    with tempfile.TemporaryDirectory() as directory:
        asyncio.run(check(Path(directory)))
    sizes = [len(arguments["Body"]) for name, arguments in server.calls if name == "upload_part"]
    assert len(sizes) == -(-len(payload) // (5 * _MIB))
    assert all(size == 5 * _MIB for size in sizes[:-1])
    assert server.objects[_published_archive(server, "big")] == payload
    assert not server.uploads


def test_part_size_grows_to_respect_the_part_limit(
    server: FakeS3, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import isolattice.s3

    monkeypatch.setattr(isolattice.s3, "_MAX_PARTS", 2)
    store = S3ArtifactStore(S3ArtifactStoreConfiguration(bucket="b", part_size=5 * _MIB))
    payload = b"y" * (11 * _MIB)
    asyncio.run(
        store.publish(
            ArtifactPublication("wide", _archive(tmp_path, payload), _manifest("wide", payload))
        )
    )
    sizes = [len(arguments["Body"]) for name, arguments in server.calls if name == "upload_part"]
    assert sizes == [-(-len(payload) // 2), len(payload) - -(-len(payload) // 2)]
    assert server.objects[_published_archive(server, "wide")] == payload


@pytest.mark.parametrize("grows", [False, True])
def test_archive_size_change_is_rejected_without_publishing(
    server: FakeS3, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, grows: bool
) -> None:
    store = S3ArtifactStore(S3ArtifactStoreConfiguration(bucket="b", part_size=5 * _MIB))
    original = b"x" if grows else b"x" * (6 * _MIB)
    archive = _archive(tmp_path, original)
    real_stat = Path.stat
    changed = False

    def change_after_stat(path: Path, *, follow_symlinks: bool = True) -> Any:
        nonlocal changed
        result = real_stat(path, follow_symlinks=follow_symlinks)
        if path == archive and not changed:
            changed = True
            archive.write_bytes(b"y" * (5 * _MIB + 2) if grows else b"y")
        return result

    monkeypatch.setattr(Path, "stat", change_after_stat)
    with pytest.raises(SandboxArtifactError) as caught:
        asyncio.run(store.publish(ArtifactPublication("k", archive, _manifest("k", original))))
    assert "changed while uploading" in str(caught.value.__cause__)
    assert not server.objects
    assert not server.uploads


def test_failed_part_aborts_the_upload(server: FakeS3, tmp_path: Path) -> None:
    store = S3ArtifactStore(S3ArtifactStoreConfiguration(bucket="b", part_size=5 * _MIB))
    payload = b"z" * (6 * _MIB)
    server.fail["upload_part"] = _error("InternalError")
    with pytest.raises(SandboxArtifactError, match="could not upload"):
        asyncio.run(
            store.publish(
                ArtifactPublication("k", _archive(tmp_path, payload), _manifest("k", payload))
            )
        )
    assert [name for name, _ in server.calls][-1] == "abort_multipart_upload"
    assert not server.uploads
    assert "k" not in server.objects


@pytest.mark.parametrize("cancelled", [False, True])
def test_multipart_and_abort_failures_are_both_preserved(
    server: FakeS3, tmp_path: Path, cancelled: bool
) -> None:
    store = S3ArtifactStore(S3ArtifactStoreConfiguration(bucket="b", part_size=5 * _MIB))
    payload = b"z" * (6 * _MIB)
    failure: BaseException = asyncio.CancelledError() if cancelled else _error("InternalError")

    async def fail_upload(**arguments: Any) -> dict[str, object]:
        raise failure

    server.upload_part = fail_upload
    server.fail["abort_multipart_upload"] = _error("AccessDenied")
    with pytest.raises(BaseExceptionGroup) as caught:
        asyncio.run(
            store.publish(
                ArtifactPublication("k", _archive(tmp_path, payload), _manifest("k", payload))
            )
        )
    primary, cleanup = caught.value.exceptions
    if cancelled:
        assert primary is failure
    else:
        assert isinstance(primary, SandboxArtifactError)
        assert primary.__cause__ is failure
    assert isinstance(cleanup, SandboxArtifactError)
    assert _code_for_test(cleanup.__cause__) == "AccessDenied"


def _code_for_test(error: BaseException | None) -> str:
    assert isinstance(error, ClientError)
    return error.response["Error"]["Code"]


def test_manifest_conflict_and_rollback_failures_are_both_preserved(
    server: FakeS3, tmp_path: Path
) -> None:
    store = S3ArtifactStore(S3ArtifactStoreConfiguration(bucket="b"))
    payload = b"payload"
    failure = _error("PreconditionFailed")
    original = server.put_object
    attempts = 0

    async def fail_manifest(**arguments: Any) -> dict[str, object]:
        nonlocal attempts
        attempts += 1
        if attempts == 2:
            raise failure
        return await original(**arguments)

    server.put_object = fail_manifest
    server.fail["delete_object"] = _error("AccessDenied")
    with pytest.raises(BaseExceptionGroup) as caught:
        asyncio.run(
            store.publish(
                ArtifactPublication("k", _archive(tmp_path, payload), _manifest("k", payload))
            )
        )
    primary, cleanup = caught.value.exceptions
    assert isinstance(primary, SandboxArtifactError)
    assert primary.__cause__ is failure
    assert isinstance(cleanup, SandboxArtifactError)
    assert _code_for_test(cleanup.__cause__) == "AccessDenied"
    assert len(_archive_names(server, "k")) == 1


@pytest.mark.parametrize("multipart", [False, True])
def test_s3_cleanup_survives_repeated_cancellation(
    server: FakeS3, tmp_path: Path, multipart: bool
) -> None:
    store = S3ArtifactStore(S3ArtifactStoreConfiguration(bucket="b", part_size=5 * _MIB))
    payload = b"z" * (6 * _MIB if multipart else 1)

    async def check() -> None:
        cleanup_started = asyncio.Event()
        release_cleanup = asyncio.Event()
        original_put = server.put_object
        original_delete = server.delete_object
        original_abort = server.abort_multipart_upload
        attempts = 0

        async def fail_upload(**arguments: Any) -> dict[str, object]:
            raise asyncio.CancelledError

        async def fail_manifest(**arguments: Any) -> dict[str, object]:
            nonlocal attempts
            attempts += 1
            if attempts == 2:
                raise _error("PreconditionFailed")
            return await original_put(**arguments)

        async def delayed_delete(**arguments: Any) -> dict[str, object]:
            cleanup_started.set()
            await release_cleanup.wait()
            return await original_delete(**arguments)

        async def delayed_abort(**arguments: Any) -> dict[str, object]:
            cleanup_started.set()
            await release_cleanup.wait()
            return await original_abort(**arguments)

        if multipart:
            server.upload_part = fail_upload
            server.abort_multipart_upload = delayed_abort
        else:
            server.put_object = fail_manifest
            server.delete_object = delayed_delete
        task = asyncio.create_task(
            store.publish(
                ArtifactPublication("k", _archive(tmp_path, payload), _manifest("k", payload))
            )
        )
        await asyncio.wait_for(cleanup_started.wait(), timeout=2)
        task.cancel()
        await asyncio.sleep(0)
        release_cleanup.set()
        with pytest.raises(BaseExceptionGroup) as caught:
            await task
        assert any(isinstance(error, asyncio.CancelledError) for error in caught.value.exceptions)
        assert not server.uploads
        assert not _archive_names(server, "k")

    asyncio.run(check())


def test_s3_cleanup_timeout_is_bounded_and_reported(server: FakeS3, tmp_path: Path) -> None:
    store = S3ArtifactStore(
        S3ArtifactStoreConfiguration(bucket="b", part_size=5 * _MIB, cleanup_timeout=0.05)
    )
    payload = b"z" * (6 * _MIB)
    server.fail["upload_part"] = _error("InternalError")

    async def check() -> None:
        finished = asyncio.Event()
        release_cleanup = asyncio.Event()

        async def stalled_abort(**arguments: Any) -> dict[str, object]:
            try:
                await release_cleanup.wait()
                return await original_abort(**arguments)
            finally:
                finished.set()

        original_abort = server.abort_multipart_upload
        server.abort_multipart_upload = stalled_abort
        with pytest.raises(ExceptionGroup) as caught:
            async with asyncio.timeout(2):
                await store.publish(
                    ArtifactPublication("k", _archive(tmp_path, payload), _manifest("k", payload))
                )
        primary, cleanup = caught.value.exceptions
        assert isinstance(primary, SandboxArtifactError)
        assert _code_for_test(primary.__cause__) == "InternalError"
        assert isinstance(cleanup, SandboxArtifactError)
        assert "timed out" in str(cleanup)
        assert len(store._cleanup_tasks) == 1
        release_cleanup.set()
        await asyncio.wait_for(finished.wait(), timeout=2)
        await asyncio.sleep(0)
        assert not store._cleanup_tasks
        assert not server.uploads

    asyncio.run(check())


def test_publish_maps_conflicts_and_failures(server: FakeS3, tmp_path: Path) -> None:
    store = S3ArtifactStore(S3ArtifactStoreConfiguration(bucket="b", part_size=5 * _MIB))
    payload = b"payload"
    archive = _archive(tmp_path, payload)

    async def check() -> None:
        server.objects["taken"] = b"other"
        server.objects["taken.manifest.json"] = _manifest("taken", b"other").to_json()
        with pytest.raises(SandboxArtifactError, match="already exists"):
            await store.publish(ArtifactPublication("taken", archive, _manifest("taken", payload)))
        assert server.objects["taken"] == b"other"

        server.fail["put_object"] = _error("InternalError")
        with pytest.raises(SandboxArtifactError, match="could not upload artifact 'a'"):
            await store.publish(ArtifactPublication("a", archive, _manifest("a", payload)))

        server.objects["b.manifest.json"] = b"{}"
        with pytest.raises(SandboxArtifactError, match="already exists"):
            await store.publish(ArtifactPublication("b", archive, _manifest("b", payload)))
        assert not _archive_names(server, "b")

        original = server.put_object
        attempts = 0

        async def manifest_fails(**arguments: Any) -> dict[str, object]:
            nonlocal attempts
            attempts += 1
            if attempts == 2:
                raise _error("SlowDown")
            return await original(**arguments)

        server.put_object = manifest_fails
        with pytest.raises(ExceptionGroup, match="outcome is unknown") as caught:
            await store.publish(ArtifactPublication("c", archive, _manifest("c", payload)))
        assert isinstance(caught.value.exceptions[0], SandboxArtifactError)
        assert len(_archive_names(server, "c")) == 1
        assert "c.manifest.json" not in server.objects

        attempts = 0

        async def manifest_cancelled(**arguments: Any) -> dict[str, object]:
            nonlocal attempts
            attempts += 1
            if attempts == 2:
                raise asyncio.CancelledError
            return await original(**arguments)

        server.put_object = manifest_cancelled
        with pytest.raises(BaseExceptionGroup, match="outcome is unknown") as caught_cancel:
            await store.publish(ArtifactPublication("d", archive, _manifest("d", payload)))
        assert isinstance(caught_cancel.value.exceptions[0], asyncio.CancelledError)
        assert len(_archive_names(server, "d")) == 1
        assert "d.manifest.json" not in server.objects

    asyncio.run(check())


def test_multipart_conflict_is_reported_and_aborted(server: FakeS3, tmp_path: Path) -> None:
    store = S3ArtifactStore(S3ArtifactStoreConfiguration(bucket="b", part_size=5 * _MIB))
    payload = b"x" * (5 * _MIB + 1)
    server.fail["complete_multipart_upload"] = _error("PreconditionFailed")
    with pytest.raises(SandboxArtifactError, match="already exists"):
        asyncio.run(
            store.publish(
                ArtifactPublication("k", _archive(tmp_path, payload), _manifest("k", payload))
            )
        )
    assert not _archive_names(server, "k")
    assert [name for name, _ in server.calls][-1] == "abort_multipart_upload"


def test_fetch_bounds_and_maps_errors(server: FakeS3, tmp_path: Path) -> None:
    store = S3ArtifactStore(S3ArtifactStoreConfiguration(bucket="b"))
    payload = b"payload" * 100
    manifest = _manifest("k", payload)
    server.objects["k"] = payload
    server.objects["k.manifest.json"] = manifest.to_json()

    async def check() -> None:
        assert (
            await store.fetch(ArtifactFetch("k", tmp_path / "ok", max_bytes=len(payload)))
            == manifest
        )
        with pytest.raises(SandboxArtifactError, match="size limit"):
            await store.fetch(ArtifactFetch("k", tmp_path / "small", max_bytes=len(payload) - 1))
        with pytest.raises(SandboxArtifactError, match="does not exist"):
            await store.fetch(ArtifactFetch("missing", tmp_path / "missing", max_bytes=10))

        server.fail["get_object"] = _error("AccessDenied")
        with pytest.raises(SandboxArtifactError, match="manifest is unreadable"):
            await store.fetch(ArtifactFetch("k", tmp_path / "denied", max_bytes=len(payload)))

        server.objects["bad.manifest.json"] = b"not json"
        server.objects["bad"] = payload
        with pytest.raises(SandboxArtifactError, match="malformed"):
            await store.fetch(ArtifactFetch("bad", tmp_path / "bad", max_bytes=len(payload)))

        server.objects["lone.manifest.json"] = _manifest("lone", payload).to_json()
        with pytest.raises(SandboxArtifactError, match="archive is unreadable"):
            await store.fetch(ArtifactFetch("lone", tmp_path / "lone", max_bytes=len(payload)))

        server.objects["huge.manifest.json"] = b"x" * (64 * 1024 + 129)
        with pytest.raises(SandboxArtifactError, match="size limit"):
            await store.fetch(ArtifactFetch("huge", tmp_path / "huge", max_bytes=len(payload)))

        # A server that understates ContentLength is still bounded while streaming.
        server.declared_length = 1
        with pytest.raises(SandboxArtifactError, match="size limit"):
            await store.fetch(ArtifactFetch("k", tmp_path / "lying", max_bytes=len(payload) - 1))
        server.objects["huge2.manifest.json"] = b"x" * (64 * 1024 + 129)
        with pytest.raises(SandboxArtifactError, match="size limit"):
            await store.fetch(ArtifactFetch("huge2", tmp_path / "huge2", max_bytes=len(payload)))
        server.objects["liar"] = payload
        server.objects["liar.manifest.json"] = _manifest("liar", b"x").to_json()
        with pytest.raises(SandboxArtifactError, match="size limit"):
            await store.fetch(ArtifactFetch("liar", tmp_path / "liar", max_bytes=10))
        server.declared_length = None

        server.fail["get_object"] = OSError("connection reset")
        with pytest.raises(SandboxArtifactError, match="manifest is unreadable"):
            await store.fetch(ArtifactFetch("k", tmp_path / "reset", max_bytes=len(payload)))

        (tmp_path / "exists").write_bytes(b"")
        with pytest.raises(SandboxArtifactError, match="archive is unreadable"):
            await store.fetch(ArtifactFetch("k", tmp_path / "exists", max_bytes=len(payload)))

    asyncio.run(check())
    assert all(body.closed for body in server.bodies)


def test_exists_and_delete_map_errors(server: FakeS3) -> None:
    store = S3ArtifactStore(S3ArtifactStoreConfiguration(bucket="b"))

    async def check() -> None:
        server.fail["head_object"] = _error("AccessDenied")
        with pytest.raises(SandboxArtifactError, match="could not check"):
            await store.exists(ArtifactExistenceRequest("k"))
        odd = RuntimeError("odd")
        odd.response = {"Error": "not a mapping"}  # pyrefly: ignore[missing-attribute]
        server.fail["head_object"] = odd
        with pytest.raises(SandboxArtifactError, match="could not check"):
            await store.exists(ArtifactExistenceRequest("k"))
        assert not await store.delete(ArtifactDeletionRequest("k"))
        server.objects["k.manifest.json"] = _manifest("k", b"data").to_json()
        server.fail["delete_object"] = _error("AccessDenied")
        with pytest.raises(SandboxArtifactError, match="deletion outcome is unknown"):
            await store.delete(ArtifactDeletionRequest("k"))
        with pytest.raises(ValueError, match="key"):
            await store.exists(ArtifactExistenceRequest("../k"))

    asyncio.run(check())


def test_missing_extra_is_reported(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setitem(sys.modules, "aiobotocore.session", None)
    store = S3ArtifactStore(S3ArtifactStoreConfiguration(bucket="b"))
    with pytest.raises(SandboxArtifactError, match=r"isolattice\[s3\]"):
        asyncio.run(store.exists(ArtifactExistenceRequest("k")))
