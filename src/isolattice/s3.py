"""S3-compatible artifact storage using aiobotocore.

Install with ``pip install "isolattice[s3]"``. Objects are written with
conditional ``If-None-Match: *`` requests so a key is never overwritten; the
endpoint must enforce conditional writes and conditional deletes. Archives are
transferred in bounded parts.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import uuid
from collections.abc import AsyncGenerator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, override

from ._async import raise_combined, raise_with_cleanup, wait_until
from .errors import SandboxArtifactError
from .models import (
    MANIFEST_SUFFIX,
    MAX_MANIFEST_BYTES,
    ArtifactDeletionRequest,
    ArtifactExistenceRequest,
    ArtifactListRequest,
    ArtifactManifest,
    _positive_number,
    validate_artifact_key,
)
from .storage import MAX_LISTED_ARTIFACTS, ArtifactFetch, ArtifactPublication, ArtifactStore

if TYPE_CHECKING:
    from pathlib import Path


__all__ = ["S3ArtifactStore", "S3ArtifactStoreConfiguration", "S3Credentials"]

_MIN_PART_SIZE = 5 * 1024 * 1024
_MAX_PARTS = 10_000
_EXISTS = frozenset({"PreconditionFailed", "ConditionalRequestConflict", "412", "409"})
_MISSING = frozenset({"NoSuchKey", "404", "NotFound"})
_GENERATION_FIELD = "_isolattice_generation"
_GENERATION = re.compile(r"[0-9a-f]{32}\Z")
_MAX_RECORD_BYTES = MAX_MANIFEST_BYTES + 128
_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class S3Credentials:
    """Static S3 credentials; the secret and token never appear in ``repr``."""

    access_key_id: str
    secret_access_key: str = field(repr=False)
    session_token: str | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        for name in ("access_key_id", "secret_access_key"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value:
                raise ValueError(f"{name} must be a nonempty string")
        if self.session_token is not None and (
            not isinstance(self.session_token, str) or not self.session_token
        ):
            raise ValueError("session_token must be a nonempty string when given")


@dataclass(frozen=True, slots=True)
class S3ArtifactStoreConfiguration:
    """Configuration for :class:`S3ArtifactStore`.

    Attributes:
        bucket: The existing bucket that holds every artifact.
        prefix: A key prefix such as ``"team-a/"``; it follows artifact key rules and
            is normalized to end with ``/``.
        endpoint_url: The S3-compatible endpoint; ``None`` uses AWS.
        region_name: The signing region; ``None`` uses the botocore default chain.
        credentials: Static credentials; ``None`` uses the botocore default chain.
        part_size: The multipart upload part size, at least 5 MiB.
        client_options: Extra keyword arguments for ``create_client``, such as
            ``config`` or ``verify``; copied into a read-only mapping.
        cleanup_timeout: Seconds to wait for upload rollback or archive deletion.
            Unfinished cleanup remains owned while the event loop is running.

    Raises:
        TypeError: If a field has the wrong type.
        ValueError: If a field is out of range.
    """

    bucket: str
    prefix: str = ""
    endpoint_url: str | None = None
    region_name: str | None = None
    credentials: S3Credentials | None = None
    part_size: int = 8 * 1024 * 1024
    client_options: Mapping[str, object] = field(default_factory=dict, repr=False)
    cleanup_timeout: float = 30.0

    def __post_init__(self) -> None:
        if not isinstance(self.bucket, str) or not self.bucket or "/" in self.bucket:
            raise ValueError("bucket must be a nonempty bucket name")
        if not isinstance(self.prefix, str):
            raise TypeError("prefix must be a string")
        prefix = self.prefix
        if prefix:
            validate_artifact_key(prefix.removesuffix("/"))
            prefix = prefix.removesuffix("/") + "/"
        for name in ("endpoint_url", "region_name"):
            value = getattr(self, name)
            if value is not None and not isinstance(value, str):
                raise TypeError(f"{name} must be a string or None")
            if value == "":
                raise ValueError(f"{name} must not be empty")
        if self.credentials is not None and not isinstance(self.credentials, S3Credentials):
            raise TypeError("credentials must be S3Credentials")
        if type(self.part_size) is not int or self.part_size < _MIN_PART_SIZE:
            raise ValueError("part_size must be an integer of at least 5 MiB")
        _positive_number(self.cleanup_timeout, "cleanup_timeout")
        if not isinstance(self.client_options, Mapping):
            raise TypeError("client_options must be a mapping")
        options = dict(self.client_options)
        if not all(isinstance(name, str) for name in options):
            raise TypeError("client_options keys must be strings")
        reserved = {"service_name", "endpoint_url", "region_name"} | {
            name for name in options if name.startswith("aws_")
        }
        if reserved & set(options):
            raise ValueError("client_options must not set the endpoint, region or credentials")
        object.__setattr__(self, "prefix", prefix)
        object.__setattr__(self, "client_options", MappingProxyType(options))
        object.__setattr__(self, "cleanup_timeout", float(self.cleanup_timeout))


def _code(error: Exception) -> str:
    response = getattr(error, "response", None)
    if isinstance(response, Mapping):
        details = response.get("Error")
        if isinstance(details, Mapping):
            return str(details.get("Code", ""))
    return ""


def _artifact_failure(error: BaseException, message: str) -> BaseException:
    if not isinstance(error, Exception):
        return error
    failure = SandboxArtifactError(message)
    failure.__cause__ = error
    return failure


def _publication_failure(key: str, error: BaseException, *, manifest: bool) -> BaseException:
    if isinstance(error, Exception) and _code(error) in _EXISTS:
        message = f"artifact {key!r} already exists"
    elif manifest:
        message = f"could not upload artifact {key!r} manifest"
    else:
        message = f"could not upload artifact {key!r}"
    return _artifact_failure(error, message)


def _archive_name(name: str, generation: str | None) -> str:
    if generation is None:
        return name
    return f"{name}/.isolattice/{generation}"


def _encode_record(manifest: ArtifactManifest, generation: str) -> bytes:
    record = json.loads(manifest.to_json())
    record[_GENERATION_FIELD] = generation
    return json.dumps(record, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _decode_record(raw: bytes) -> tuple[ArtifactManifest, str | None]:
    try:
        record = json.loads(raw)
    except (UnicodeDecodeError, ValueError, RecursionError) as error:
        raise ValueError("artifact manifest is not valid JSON") from error
    if not isinstance(record, dict):
        raise ValueError("artifact manifest is not an object")
    generation: str | None = None
    if _GENERATION_FIELD in record:
        candidate = record.pop(_GENERATION_FIELD)
        if not isinstance(candidate, str) or _GENERATION.fullmatch(candidate) is None:
            raise ValueError("artifact storage generation is malformed")
        generation = candidate
    manifest = ArtifactManifest.from_json(
        json.dumps(record, sort_keys=True, separators=(",", ":")).encode("utf-8")
    )
    return manifest, generation


def _read_small_archive(path: Path, limit: int) -> bytes:
    with path.open("rb") as file:
        return file.read(limit + 1)


class S3ArtifactStore(ArtifactStore):
    """Store artifacts as objects in one S3 bucket below an optional key prefix.

    The client is created per operation from an aiobotocore session, so the store
    holds no open connections between operations and needs no explicit closing.
    """

    def __init__(self, configuration: S3ArtifactStoreConfiguration, /) -> None:
        """Use the configured bucket and client settings.

        Raises:
            TypeError: If ``configuration`` is not an ``S3ArtifactStoreConfiguration``.
        """
        if not isinstance(configuration, S3ArtifactStoreConfiguration):
            raise TypeError("configuration must be an S3ArtifactStoreConfiguration")
        self._bucket = configuration.bucket
        self._prefix = configuration.prefix
        self._endpoint_url = configuration.endpoint_url
        self._region_name = configuration.region_name
        self._credentials = configuration.credentials
        self._part_size = configuration.part_size
        self._options = dict(configuration.client_options)
        self._cleanup_timeout = configuration.cleanup_timeout
        self._cleanup_tasks: set[asyncio.Task[None]] = set()

    @property
    def bucket(self) -> str:
        """The bucket that holds every artifact."""
        return self._bucket

    @property
    def prefix(self) -> str:
        """The normalized key prefix, empty or ending with ``/``."""
        return self._prefix

    def _names(self, key: str) -> tuple[str, str]:
        validate_artifact_key(key)
        name = self._prefix + key
        return name, name + MANIFEST_SUFFIX

    @asynccontextmanager
    async def _client(self, *, single_attempt: bool = False) -> AsyncGenerator[Any]:
        try:
            from aiobotocore.config import AioConfig
            from aiobotocore.session import get_session
            from botocore.config import Config
        except ImportError as error:
            raise SandboxArtifactError(
                'S3ArtifactStore requires the "isolattice[s3]" extra'
            ) from error
        arguments: dict[str, object] = dict(self._options)
        if single_attempt:
            existing_config = arguments.get("config")
            if existing_config is not None and not isinstance(existing_config, Config):
                raise SandboxArtifactError("S3 client config must be a botocore Config")
            one_attempt = AioConfig(retries={"total_max_attempts": 1})
            arguments["config"] = (
                one_attempt if existing_config is None else existing_config.merge(one_attempt)
            )
        if self._endpoint_url is not None:
            arguments["endpoint_url"] = self._endpoint_url
        if self._region_name is not None:
            arguments["region_name"] = self._region_name
        if self._credentials is not None:
            arguments["aws_access_key_id"] = self._credentials.access_key_id
            arguments["aws_secret_access_key"] = self._credentials.secret_access_key
            if self._credentials.session_token is not None:
                arguments["aws_session_token"] = self._credentials.session_token
        async with get_session().create_client("s3", **arguments) as client:
            yield client

    async def _put_new(self, client: Any, name: str, body: bytes) -> None:
        await client.put_object(Bucket=self._bucket, Key=name, Body=body, IfNoneMatch="*")

    def _late_cleanup_done(self, task: asyncio.Task[None]) -> None:
        self._cleanup_tasks.discard(task)
        try:
            task.result()
        except BaseException as error:
            _LOGGER.error("Late S3 artifact cleanup failed: %s", type(error).__name__)
        else:
            _LOGGER.warning("S3 artifact cleanup completed after its deadline")

    async def _cleanup(
        self,
        key: str,
        name: str,
        *,
        upload_id: str | None = None,
        message: str | None = None,
    ) -> tuple[BaseException | None, asyncio.CancelledError | None]:
        if message is None:
            if upload_id is None:
                message = f"could not delete incomplete artifact {key!r}"
            else:
                message = f"could not abort upload for artifact {key!r}"

        async def cleanup() -> None:
            try:
                async with self._client() as client:
                    if upload_id is None:
                        await client.delete_object(Bucket=self._bucket, Key=name)
                    else:
                        await client.abort_multipart_upload(
                            Bucket=self._bucket, Key=name, UploadId=upload_id
                        )
            except Exception as error:
                raise SandboxArtifactError(message) from error

        task = asyncio.create_task(cleanup())
        self._cleanup_tasks.add(task)
        deadline = asyncio.get_running_loop().time() + self._cleanup_timeout
        interrupted = await wait_until(task, deadline)
        if not task.done():
            task.add_done_callback(self._late_cleanup_done)
            return SandboxArtifactError(f"{message}: cleanup timed out"), interrupted
        self._cleanup_tasks.discard(task)
        try:
            task.result()
        except BaseException as error:
            return error, interrupted
        return None, interrupted

    async def _upload(self, client: Any, key: str, name: str, archive: Path) -> None:
        size = (await asyncio.to_thread(archive.stat)).st_size
        if size <= self._part_size:
            data = await asyncio.to_thread(_read_small_archive, archive, self._part_size)
            if len(data) != size:
                raise SandboxArtifactError("artifact archive changed while uploading")
            await self._put_new(client, name, data)
            return
        part_size = max(self._part_size, -(-size // _MAX_PARTS))
        upload = await client.create_multipart_upload(Bucket=self._bucket, Key=name)
        upload_id = upload["UploadId"]
        try:
            parts: list[dict[str, object]] = []
            received = 0
            with archive.open("rb") as file:
                while block := await asyncio.to_thread(file.read, part_size):
                    received += len(block)
                    if received > size:
                        raise SandboxArtifactError("artifact archive changed while uploading")
                    number = len(parts) + 1
                    response = await client.upload_part(
                        Bucket=self._bucket,
                        Key=name,
                        UploadId=upload_id,
                        PartNumber=number,
                        Body=block,
                    )
                    parts.append({"PartNumber": number, "ETag": response["ETag"]})
            if received != size:
                raise SandboxArtifactError("artifact archive changed while uploading")
            await client.complete_multipart_upload(
                Bucket=self._bucket,
                Key=name,
                UploadId=upload_id,
                MultipartUpload={"Parts": parts},
                IfNoneMatch="*",
            )
        except BaseException as error:
            cleanup_error, interrupted = await self._cleanup(key, name, upload_id=upload_id)
            if cleanup_error is not None or interrupted is not None:
                raise_with_cleanup(
                    "artifact upload and multipart abort failed",
                    _publication_failure(key, error, manifest=False),
                    cleanup_error,
                    interrupted,
                )
            raise

    @override
    async def publish(self, publication: ArtifactPublication, /) -> None:
        """Upload the archive, then its manifest, both refusing existing objects."""
        if not isinstance(publication, ArtifactPublication):
            raise TypeError("request must be an ArtifactPublication")
        key = publication.key
        archive = publication.archive
        manifest = publication.manifest
        name, record = self._names(key)
        generation = uuid.uuid4().hex
        archive_name = _archive_name(name, generation)
        encoded = _encode_record(manifest, generation)
        async with self._client() as client:
            try:
                await self._upload(client, key, archive_name, archive)
            except BaseExceptionGroup as error:
                error.add_note(f"upload state for {archive_name!r} may need reconciliation")
                raise
            except asyncio.CancelledError as error:
                error.add_note(f"upload state for {archive_name!r} may need reconciliation")
                raise
            except Exception as error:
                failure = _publication_failure(key, error, manifest=False)
                failure.add_note(f"upload state for {archive_name!r} may need reconciliation")
                raise failure from error
            try:
                async with self._client(single_attempt=True) as publisher:
                    await self._put_new(publisher, record, encoded)
            except BaseException as error:
                failure = _publication_failure(key, error, manifest=True)
                if isinstance(error, Exception) and _code(error) in _EXISTS:
                    try:
                        existing, _ = await self._read(client, record, None, _MAX_RECORD_BYTES)
                    except BaseException as confirmation:
                        if (
                            not isinstance(confirmation, Exception)
                            or _code(confirmation) not in _MISSING
                        ):
                            uncertainty = SandboxArtifactError(
                                f"artifact {key!r} publication outcome is unknown; "
                                f"candidate {archive_name!r} was retained for reconciliation"
                            )
                            if isinstance(confirmation, Exception):
                                uncertainty.__cause__ = confirmation
                                raise_with_cleanup(
                                    "artifact publication outcome is unknown", failure, uncertainty
                                )
                            raise_with_cleanup(
                                "artifact publication outcome is unknown",
                                failure,
                                confirmation,
                                uncertainty,
                            )
                    else:
                        if existing == encoded:
                            return
                    cleanup_error, interrupted = await self._cleanup(key, archive_name)
                    raise_with_cleanup(
                        "artifact manifest upload and cleanup failed",
                        failure,
                        cleanup_error,
                        interrupted,
                    )
                uncertainty = SandboxArtifactError(
                    f"artifact {key!r} publication outcome is unknown; "
                    f"candidate {archive_name!r} was retained for reconciliation"
                )
                raise_with_cleanup("artifact publication outcome is unknown", failure, uncertainty)

    async def _read(
        self, client: Any, name: str, destination: Path | None, limit: int
    ) -> tuple[bytes, str | None]:
        response = await client.get_object(Bucket=self._bucket, Key=name)
        etag = response.get("ETag")
        if not isinstance(etag, str) or not etag:
            etag = None
        received = 0
        data = bytearray()
        async with response["Body"] as body:
            length = response.get("ContentLength")
            if isinstance(length, int) and length > limit:
                raise SandboxArtifactError("stored artifact exceeds its size limit")
            if destination is None:
                async for chunk in body.iter_chunks(65536):
                    received += len(chunk)
                    if received > limit:
                        raise SandboxArtifactError("stored artifact exceeds its size limit")
                    data.extend(chunk)
                return bytes(data), etag
            descriptor = os.open(
                destination,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0),
                0o600,
            )
            with os.fdopen(descriptor, "wb") as file:
                async for chunk in body.iter_chunks(1024 * 1024):
                    received += len(chunk)
                    if received > limit:
                        raise SandboxArtifactError("stored artifact exceeds its size limit")
                    await asyncio.to_thread(file.write, chunk)
                await asyncio.to_thread(file.flush)
        return b"", etag

    @override
    async def fetch(self, retrieval: ArtifactFetch, /) -> ArtifactManifest:
        """Download the manifest, then stream at most ``max_bytes`` of the archive."""
        if not isinstance(retrieval, ArtifactFetch):
            raise TypeError("request must be an ArtifactFetch")
        key = retrieval.key
        destination = retrieval.destination
        max_bytes = retrieval.max_bytes
        name, record = self._names(key)
        async with self._client() as client:
            try:
                raw, _ = await self._read(client, record, None, _MAX_RECORD_BYTES)
            except SandboxArtifactError:
                raise
            except Exception as error:
                if _code(error) in _MISSING:
                    raise SandboxArtifactError(f"artifact {key!r} does not exist") from error
                raise SandboxArtifactError(f"artifact {key!r} manifest is unreadable") from error
            try:
                manifest, generation = _decode_record(raw)
            except ValueError as error:
                raise SandboxArtifactError(f"artifact {key!r} manifest is malformed") from error
            if manifest.size > max_bytes:
                raise SandboxArtifactError("stored artifact exceeds its size limit")
            try:
                await self._read(client, _archive_name(name, generation), destination, max_bytes)
            except SandboxArtifactError:
                raise
            except Exception as error:
                raise SandboxArtifactError(f"artifact {key!r} archive is unreadable") from error
        return manifest

    @override
    async def list(self, request: ArtifactListRequest, /) -> tuple[str, ...]:
        """List keys with a published manifest below the store prefix."""
        if not isinstance(request, ArtifactListRequest):
            raise TypeError("request must be an ArtifactListRequest")
        prefix = request.prefix
        keys: list[str] = []
        async with self._client() as client:
            try:
                paginator = client.get_paginator("list_objects_v2")
                async for page in paginator.paginate(
                    Bucket=self._bucket, Prefix=self._prefix + prefix
                ):
                    for item in page.get("Contents", ()):
                        name = item.get("Key", "")
                        if not name.endswith(MANIFEST_SUFFIX):
                            continue
                        key = name[len(self._prefix) :].removesuffix(MANIFEST_SUFFIX)
                        try:
                            validate_artifact_key(key)
                        except ValueError:
                            continue
                        keys.append(key)
                        if len(keys) > MAX_LISTED_ARTIFACTS:
                            raise SandboxArtifactError(
                                f"more than {MAX_LISTED_ARTIFACTS} artifacts match the prefix"
                            )
            except SandboxArtifactError:
                raise
            except Exception as error:
                raise SandboxArtifactError("could not list the S3 artifact store") from error
        return tuple(sorted(keys))

    @override
    async def exists(self, request: ArtifactExistenceRequest, /) -> bool:
        """Report whether the manifest object exists."""
        if not isinstance(request, ArtifactExistenceRequest):
            raise TypeError("request must be an ArtifactExistenceRequest")
        key = request.key
        _, record = self._names(key)
        async with self._client() as client:
            try:
                await client.head_object(Bucket=self._bucket, Key=record)
            except Exception as error:
                if _code(error) in _MISSING:
                    return False
                raise SandboxArtifactError(f"could not check artifact {key!r}") from error
        return True

    @override
    async def delete(self, request: ArtifactDeletionRequest, /) -> bool:
        """Delete only the observed generation, refusing a concurrent replacement."""
        if not isinstance(request, ArtifactDeletionRequest):
            raise TypeError("request must be an ArtifactDeletionRequest")
        key = request.key
        name, record = self._names(key)
        async with self._client() as client:
            try:
                raw, etag = await self._read(client, record, None, _MAX_RECORD_BYTES)
            except SandboxArtifactError:
                raise
            except Exception as error:
                if _code(error) in _MISSING:
                    return False
                raise SandboxArtifactError(
                    f"could not read artifact {key!r} for deletion"
                ) from error
            try:
                _, generation = _decode_record(raw)
            except ValueError as error:
                raise SandboxArtifactError(f"artifact {key!r} manifest is malformed") from error
            if etag is None:
                raise SandboxArtifactError(
                    f"artifact {key!r} cannot be deleted safely without a manifest ETag"
                )
            archive_name = _archive_name(name, generation)
            try:
                await client.delete_object(Bucket=self._bucket, Key=record, IfMatch=etag)
            except asyncio.CancelledError as error:
                error.add_note(
                    f"deletion of artifact {key!r} is unknown; "
                    f"archive {archive_name!r} was retained"
                )
                raise
            except Exception as error:
                if _code(error) in _EXISTS | _MISSING:
                    raise SandboxArtifactError(
                        f"artifact {key!r} changed during deletion"
                    ) from error
                raise SandboxArtifactError(
                    f"artifact {key!r} deletion outcome is unknown; "
                    f"archive {archive_name!r} was retained"
                ) from error
            cleanup_error, interrupted = await self._cleanup(
                key,
                archive_name,
                message=(
                    f"manifest for {key!r} was deleted; "
                    f"cleanup of archive {archive_name!r} is unconfirmed"
                ),
            )
            if interrupted is not None:
                interrupted.add_note(
                    f"manifest for {key!r} was deleted; check cleanup of archive {archive_name!r}"
                )
            raise_combined("artifact deletion and cleanup failed", cleanup_error, interrupted)
        return True
