"""Live S3-compatible artifact storage: conformance, multipart, tampering and credentials.

Every test writes below a unique key prefix in an existing bucket and removes
every object under that prefix afterwards. Nothing else in the bucket is touched.
"""

import asyncio
import base64
import json
import os
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from botocore.exceptions import ClientError

from isolattice import (
    ArtifactDeletionRequest,
    ArtifactExistenceRequest,
    ArtifactFetch,
    ArtifactKind,
    ArtifactListRequest,
    ArtifactPublication,
    Capability,
    ExecutionRequest,
    PodmanBackend,
    PodmanBackendConfiguration,
    S3ArtifactStoreConfiguration,
    Sandbox,
    SandboxArtifactError,
    SandboxConfiguration,
    SandboxCreateRequest,
    SandboxPolicy,
    SnapshotRequest,
    TerminationPolicy,
)
from isolattice._artifacts import WORKSPACE_FORMAT, seal
from isolattice.s3 import S3ArtifactStore, S3Credentials
from isolattice.testing import ArtifactStoreCheck, check_artifact_store

pytestmark = pytest.mark.s3

_PART = 5 * 1024 * 1024
_MAX_BYTES = 64 * 1024 * 1024


async def _client_call(config: tuple[str, str, str, str], operation: str, **arguments: Any) -> Any:
    from aiobotocore.session import get_session

    endpoint, _, access_key_id, secret_access_key = config
    async with get_session().create_client(
        "s3",
        endpoint_url=endpoint,
        region_name="us-east-1",
        aws_access_key_id=access_key_id,
        aws_secret_access_key=secret_access_key,
    ) as client:
        response = await getattr(client, operation)(**arguments)
        if operation == "get_object":
            async with response["Body"] as body:
                return await body.read()
        return response


async def _objects(config: tuple[str, str, str, str], prefix: str) -> list[str]:
    response = await _client_call(config, "list_objects_v2", Bucket=config[1], Prefix=prefix)
    return [item["Key"] for item in response.get("Contents", [])]


async def _published_archive(config: tuple[str, str, str, str], prefix: str, key: str) -> str:
    record = await _client_call(
        config, "get_object", Bucket=config[1], Key=f"{prefix}/{key}.manifest.json"
    )
    generation = json.loads(record)["_isolattice_generation"]
    return f"{prefix}/{key}/.isolattice/{generation}"


async def _remove_prefix(config: tuple[str, str, str, str], prefix: str) -> None:
    response = await _client_call(config, "list_multipart_uploads", Bucket=config[1], Prefix=prefix)
    for upload in response.get("Uploads", []):
        await _client_call(
            config,
            "abort_multipart_upload",
            Bucket=config[1],
            Key=upload["Key"],
            UploadId=upload["UploadId"],
        )
    for name in await _objects(config, prefix):
        await _client_call(config, "delete_object", Bucket=config[1], Key=name)


@pytest.fixture
def s3_prefix(s3_config: tuple[str, str, str, str]) -> Iterator[str]:
    prefix = f"isolattice-test/{uuid.uuid4().hex}"
    yield prefix
    asyncio.run(_remove_prefix(s3_config, prefix + "/"))
    assert asyncio.run(_objects(s3_config, prefix + "/")) == []
    uploads = asyncio.run(
        _client_call(s3_config, "list_multipart_uploads", Bucket=s3_config[1], Prefix=prefix + "/")
    )
    assert not uploads.get("Uploads", [])


def _store(
    config: tuple[str, str, str, str], prefix: str, *, secret: str | None = None
) -> S3ArtifactStore:
    endpoint, bucket, access_key_id, secret_access_key = config
    return S3ArtifactStore(
        S3ArtifactStoreConfiguration(
            bucket=bucket,
            prefix=prefix,
            endpoint_url=endpoint,
            region_name="us-east-1",
            credentials=S3Credentials(access_key_id, secret or secret_access_key),
            part_size=_PART,
        )
    )


def test_store_meets_the_artifact_store_contract(
    s3_config: tuple[str, str, str, str], s3_prefix: str, tmp_path: Path
) -> None:
    asyncio.run(check_artifact_store(ArtifactStoreCheck(_store(s3_config, s3_prefix), tmp_path)))
    assert asyncio.run(_objects(s3_config, s3_prefix + "/")) == []


def test_multipart_archive_round_trips_byte_for_byte(
    s3_config: tuple[str, str, str, str], s3_prefix: str, tmp_path: Path
) -> None:
    async def check() -> None:
        store = _store(s3_config, s3_prefix)
        archive = tmp_path / "archive"
        payload = os.urandom(2 * _PART + 12345)
        archive.write_bytes(payload)
        manifest = await seal(
            ArtifactKind.WORKSPACE_SNAPSHOT, "test", WORKSPACE_FORMAT, archive, "big"
        )
        await store.publish(ArtifactPublication("big", archive, manifest))
        assert set(await _objects(s3_config, s3_prefix + "/")) == {
            await _published_archive(s3_config, s3_prefix, "big"),
            f"{s3_prefix}/big.manifest.json",
        }
        with pytest.raises(SandboxArtifactError, match="already exists"):
            await store.publish(ArtifactPublication("big", archive, manifest))
        fetched = tmp_path / "fetched"
        assert await store.fetch(ArtifactFetch("big", fetched, max_bytes=_MAX_BYTES)) == manifest
        assert fetched.read_bytes() == payload
        with pytest.raises(SandboxArtifactError, match="size limit"):
            await store.fetch(ArtifactFetch("big", tmp_path / "bounded", max_bytes=_PART))
        assert await store.delete(ArtifactDeletionRequest("big"))
        assert not await store.exists(ArtifactExistenceRequest("big"))
        with pytest.raises(SandboxArtifactError, match="does not exist"):
            await store.fetch(ArtifactFetch("big", tmp_path / "missing", max_bytes=_MAX_BYTES))

    asyncio.run(check())


def test_concurrent_multipart_publications_never_overwrite(
    s3_config: tuple[str, str, str, str], s3_prefix: str, tmp_path: Path
) -> None:
    async def check() -> None:
        store = _store(s3_config, s3_prefix)
        payloads = (b"a" * (_PART + 31), b"b" * (_PART + 47))
        archives = (tmp_path / "first", tmp_path / "second")
        for archive, payload in zip(archives, payloads, strict=True):
            archive.write_bytes(payload)
        manifests = [
            await seal(ArtifactKind.WORKSPACE_SNAPSHOT, "test", WORKSPACE_FORMAT, archive, "race")
            for archive in archives
        ]
        results = await asyncio.gather(
            *(
                store.publish(ArtifactPublication("race", archive, manifest))
                for archive, manifest in zip(archives, manifests, strict=True)
            ),
            return_exceptions=True,
        )
        winners = [index for index, result in enumerate(results) if result is None]
        assert len(winners) == 1, results
        failure = results[1 - winners[0]]
        assert isinstance(failure, SandboxArtifactError)
        assert "already exists" in str(failure)
        destination = tmp_path / "winner"
        assert (
            await store.fetch(ArtifactFetch("race", destination, max_bytes=_MAX_BYTES))
            == manifests[winners[0]]
        )
        assert destination.read_bytes() == payloads[winners[0]]
        pending = await _client_call(
            s3_config, "list_multipart_uploads", Bucket=s3_config[1], Prefix=s3_prefix + "/"
        )
        assert not pending.get("Uploads", [])
        assert await store.delete(ArtifactDeletionRequest("race"))

    asyncio.run(check())


def test_stale_manifest_etag_cannot_delete_a_republished_artifact(
    s3_config: tuple[str, str, str, str], s3_prefix: str, tmp_path: Path
) -> None:
    async def check() -> None:
        store = _store(s3_config, s3_prefix)
        archive = tmp_path / "archive"
        payload = b"same bytes"
        archive.write_bytes(payload)
        manifest = await seal(
            ArtifactKind.WORKSPACE_SNAPSHOT, "test", WORKSPACE_FORMAT, archive, "race"
        )
        await store.publish(ArtifactPublication("race", archive, manifest))
        record_name = f"{s3_prefix}/race.manifest.json"
        async with store._client() as client:
            response = await client.get_object(Bucket=s3_config[1], Key=record_name)
            async with response["Body"] as body:
                await body.read()
            old_etag = response["ETag"]
        assert await store.delete(ArtifactDeletionRequest("race"))
        await store.publish(ArtifactPublication("race", archive, manifest))
        async with store._client() as client:
            with pytest.raises(ClientError) as caught:
                await client.delete_object(Bucket=s3_config[1], Key=record_name, IfMatch=old_etag)
        assert caught.value.response["Error"]["Code"] in {"PreconditionFailed", "412"}
        destination = tmp_path / "fetched"
        assert (
            await store.fetch(ArtifactFetch("race", destination, max_bytes=_MAX_BYTES)) == manifest
        )
        assert destination.read_bytes() == payload
        assert await store.delete(ArtifactDeletionRequest("race"))

    asyncio.run(check())


def test_existing_manifest_and_archive_remain_readable_and_deletable(
    s3_config: tuple[str, str, str, str], s3_prefix: str, tmp_path: Path
) -> None:
    async def check() -> None:
        store = _store(s3_config, s3_prefix)
        archive = tmp_path / "archive"
        payload = b"existing artifact"
        archive.write_bytes(payload)
        manifest = await seal(
            ArtifactKind.WORKSPACE_SNAPSHOT, "test", WORKSPACE_FORMAT, archive, "existing"
        )
        await _client_call(
            s3_config, "put_object", Bucket=s3_config[1], Key=f"{s3_prefix}/existing", Body=payload
        )
        await _client_call(
            s3_config,
            "put_object",
            Bucket=s3_config[1],
            Key=f"{s3_prefix}/existing.manifest.json",
            Body=manifest.to_json(),
        )
        destination = tmp_path / "fetched"
        assert (
            await store.fetch(ArtifactFetch("existing", destination, max_bytes=_MAX_BYTES))
            == manifest
        )
        assert destination.read_bytes() == payload
        assert await store.delete(ArtifactDeletionRequest("existing"))
        assert await _objects(s3_config, s3_prefix + "/") == []

    asyncio.run(check())


def test_listing_returns_only_published_keys_under_the_prefix(
    s3_config: tuple[str, str, str, str], s3_prefix: str, tmp_path: Path
) -> None:
    store = _store(s3_config, s3_prefix)

    async def check() -> None:
        archive = tmp_path / "archive"
        archive.write_bytes(b"listed")
        for key in ("jobs/a", "jobs/b", "other"):
            manifest = await seal(
                ArtifactKind.WORKSPACE_SNAPSHOT, "test", WORKSPACE_FORMAT, archive, key
            )
            await store.publish(ArtifactPublication(key, archive, manifest))
        # An archive object without a manifest is incomplete and never listed.
        await _client_call(
            s3_config, "put_object", Bucket=s3_config[1], Key=f"{s3_prefix}/jobs/c", Body=b"x"
        )
        assert await store.list(ArtifactListRequest("jobs/")) == ("jobs/a", "jobs/b")
        assert await store.list(ArtifactListRequest()) == ("jobs/a", "jobs/b", "other")
        assert await store.list(ArtifactListRequest("missing/")) == ()
        for key in ("jobs/a", "jobs/b", "other"):
            assert await store.delete(ArtifactDeletionRequest(key))
        assert await store.list(ArtifactListRequest()) == ()
        await _client_call(
            s3_config, "delete_object", Bucket=s3_config[1], Key=f"{s3_prefix}/jobs/c"
        )
        assert await _objects(s3_config, s3_prefix + "/") == []

    asyncio.run(check())


def test_wrong_credentials_fail_closed_without_leaking_the_secret(
    s3_config: tuple[str, str, str, str], s3_prefix: str, tmp_path: Path
) -> None:
    secret = "wrong-" + uuid.uuid4().hex
    store = _store(s3_config, s3_prefix, secret=secret)

    async def check() -> None:
        archive = tmp_path / "archive"
        archive.write_bytes(b"data")
        manifest = await seal(
            ArtifactKind.WORKSPACE_SNAPSHOT, "test", WORKSPACE_FORMAT, archive, "key"
        )
        failures: list[SandboxArtifactError] = []
        for operation in (
            store.exists(ArtifactExistenceRequest("key")),
            store.publish(ArtifactPublication("key", archive, manifest)),
            store.fetch(ArtifactFetch("key", tmp_path / "fetched", max_bytes=_MAX_BYTES)),
        ):
            with pytest.raises(SandboxArtifactError) as caught:
                await operation
            failures.append(caught.value)
        for failure in failures:
            assert secret not in str(failure)
            assert secret not in repr(failure.__cause__)
        assert secret not in repr(store)

    asyncio.run(check())
    assert asyncio.run(_objects(s3_config, s3_prefix + "/")) == []


@pytest.mark.podman
def test_podman_workspace_snapshot_round_trips_through_s3_and_detects_tampering(
    s3_config: tuple[str, str, str, str],
    s3_prefix: str,
    podman_config: tuple[str, str],
) -> None:
    connection, image = podman_config
    policy = SandboxPolicy(
        workspace=True,
        required_capabilities=(Capability.WORKSPACE, Capability.SNAPSHOTS),
        termination=TerminationPolicy(verification_interval=0.1),
    )

    async def check() -> None:
        store = _store(s3_config, s3_prefix)
        backend = PodmanBackend(PodmanBackendConfiguration(connection=connection, image=image))
        async with Sandbox(SandboxConfiguration(backend=backend, artifact_store=store)) as sandbox:
            async with await sandbox.create(SandboxCreateRequest(policy=policy)) as first:
                written = await first.run(
                    ExecutionRequest(
                        argv=("/bin/sh", "-c", "printf persisted > /workspace/data.txt")
                    )
                )
                assert written.exit_code == 0, written.stderr
                manifest = await first.snapshot(SnapshotRequest("workspace.tar"))
                assert manifest.kind is ArtifactKind.WORKSPACE_SNAPSHOT
            async with await sandbox.create(
                SandboxCreateRequest(policy=policy, workspace_snapshot="workspace.tar")
            ) as second:
                restored = await second.run(
                    ExecutionRequest(argv=("/bin/cat", "/workspace/data.txt"))
                )
                assert restored.stdout == b"persisted"

            # Same size, different bytes: only the SHA-256 manifest can catch it.
            name = await _published_archive(s3_config, s3_prefix, "workspace.tar")
            original = await _client_call(s3_config, "get_object", Bucket=s3_config[1], Key=name)
            tampered = bytearray(original)
            tampered[-1] ^= 0xFF
            await _client_call(
                s3_config, "put_object", Bucket=s3_config[1], Key=name, Body=bytes(tampered)
            )
            with pytest.raises(SandboxArtifactError, match="integrity manifest"):
                await sandbox.create(
                    SandboxCreateRequest(policy=policy, workspace_snapshot="workspace.tar")
                )

    asyncio.run(check())


@pytest.mark.podman
def test_signed_podman_workspace_snapshot_round_trips_through_s3_and_rejects_tampering(
    s3_config: tuple[str, str, str, str],
    s3_prefix: str,
    podman_config: tuple[str, str],
    tmp_path: Path,
) -> None:
    signing = pytest.importorskip("isolattice.signing")
    ed25519 = pytest.importorskip("cryptography.hazmat.primitives.asymmetric.ed25519")
    signer = signing.Ed25519ArtifactSigner(
        signing.Ed25519SignerConfiguration("rustfs-test-key", ed25519.Ed25519PrivateKey.generate())
    )
    verifier = signing.Ed25519ArtifactVerifier(
        signing.Ed25519VerifierConfiguration(signer.key_id, signer.public_key_bytes)
    )
    connection, image = podman_config
    policy = SandboxPolicy(
        workspace=True,
        required_capabilities=(Capability.WORKSPACE, Capability.SNAPSHOTS),
        termination=TerminationPolicy(verification_interval=0.1),
    )

    async def check() -> None:
        store = _store(s3_config, s3_prefix)
        backend = PodmanBackend(PodmanBackendConfiguration(connection=connection, image=image))
        async with Sandbox(
            SandboxConfiguration(
                backend=backend,
                artifact_store=store,
                artifact_signer=signer,
                trusted_artifact_verifiers={verifier.key_id: verifier},
                require_signed_artifacts=True,
            )
        ) as sandbox:
            async with await sandbox.create(SandboxCreateRequest(policy=policy)) as source:
                written = await source.run(
                    ExecutionRequest(argv=("/bin/sh", "-c", "printf signed > /workspace/data.txt"))
                )
                assert written.exit_code == 0, written.stderr
                manifest = await source.snapshot(SnapshotRequest("signed.tar"))
                assert manifest.signature is not None
                assert manifest.signature.key_id == signer.key_id

            fetched = tmp_path / "fetched"
            assert (
                await store.fetch(ArtifactFetch("signed.tar", fetched, max_bytes=_MAX_BYTES))
                == manifest
            )
            assert fetched.stat().st_size == manifest.size
            async with await sandbox.create(
                SandboxCreateRequest(policy=policy, workspace_snapshot="signed.tar")
            ) as restored:
                result = await restored.run(
                    ExecutionRequest(argv=("/bin/cat", "/workspace/data.txt"))
                )
                assert result.stdout == b"signed"

            async with Sandbox(
                SandboxConfiguration(backend=backend, artifact_store=store)
            ) as untrusted:
                with pytest.raises(SandboxArtifactError, match="not trusted"):
                    await untrusted.create(
                        SandboxCreateRequest(policy=policy, workspace_snapshot="signed.tar")
                    )

            record_name = f"{s3_prefix}/signed.tar.manifest.json"
            name = await _published_archive(s3_config, s3_prefix, "signed.tar")
            original_record = await _client_call(
                s3_config, "get_object", Bucket=s3_config[1], Key=record_name
            )
            for alteration, message in (
                ("signature", "signature is invalid"),
                ("manifest", "signature is invalid"),
                ("unsigned", "unsigned"),
            ):
                record = json.loads(original_record)
                if alteration == "signature":
                    record["signature"]["value"] = base64.b64encode(b"\0" * 64).decode("ascii")
                elif alteration == "manifest":
                    record["backend"] = "attacker-controlled"
                else:
                    del record["signature"]
                await _client_call(
                    s3_config,
                    "put_object",
                    Bucket=s3_config[1],
                    Key=record_name,
                    Body=json.dumps(record).encode(),
                )
                with pytest.raises(SandboxArtifactError, match=message):
                    await sandbox.create(
                        SandboxCreateRequest(policy=policy, workspace_snapshot="signed.tar")
                    )

            await _client_call(
                s3_config, "put_object", Bucket=s3_config[1], Key=record_name, Body=original_record
            )
            original_archive = await _client_call(
                s3_config, "get_object", Bucket=s3_config[1], Key=name
            )
            tampered = bytearray(original_archive)
            tampered[-1] ^= 0xFF
            await _client_call(
                s3_config, "put_object", Bucket=s3_config[1], Key=name, Body=bytes(tampered)
            )
            with pytest.raises(SandboxArtifactError, match="integrity manifest"):
                await sandbox.create(
                    SandboxCreateRequest(policy=policy, workspace_snapshot="signed.tar")
                )

    asyncio.run(check())
