"""Contract tests for the local artifact store and public extension points."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import re
import sys
import threading
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, override

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from isolattice import (
    ArtifactDeletionRequest,
    ArtifactExistenceRequest,
    ArtifactFetch,
    ArtifactKind,
    ArtifactListRequest,
    ArtifactManifest,
    ArtifactPublication,
    ArtifactStore,
    CommandRequest,
    CommandRunner,
    EventKind,
    LocalArtifactStore,
    LocalArtifactStoreConfiguration,
    LoggingEventSink,
    LoggingEventSinkConfiguration,
    SandboxArtifactError,
    SandboxEvent,
    SubprocessRunner,
)
from isolattice import storage as storage_module
from isolattice.testing import ArtifactStoreCheck, ConformanceError, check_artifact_store

if TYPE_CHECKING:
    from typing import BinaryIO

_DEVICE = re.compile(r"(?:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\..*)?\Z", re.IGNORECASE)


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


def _store(tmp_path: Path) -> LocalArtifactStore:
    root = tmp_path / "store"
    root.mkdir()
    return LocalArtifactStore(LocalArtifactStoreConfiguration(root))


def _archive(tmp_path: Path, payload: bytes, name: str = "archive") -> Path:
    path = tmp_path / name
    path.write_bytes(payload)
    return path


def test_local_store_passes_the_conformance_check(tmp_path: Path) -> None:
    store = _store(tmp_path)
    work = tmp_path / "work"
    work.mkdir()
    asyncio.run(check_artifact_store(ArtifactStoreCheck(store, work)))
    assert [path for path in store.root.rglob("*") if path.is_file()] == []


def test_local_store_round_trips_a_long_filename(tmp_path: Path) -> None:
    store = _store(tmp_path)
    if os.name == "nt":
        name_length = 250 - len(str(store.root)) - 1 - len(storage_module.MANIFEST_SUFFIX)
        if name_length < 1 or len(str(store.root)) > 220:
            pytest.skip("test directory is too long to construct a portable artifact path")
    else:
        name_length = 220
    key = "k" * name_length
    payload = b"long-name artifact"
    archive = _archive(tmp_path, payload)
    manifest = _manifest(key, payload)

    async def check() -> None:
        await store.publish(ArtifactPublication(key, archive, manifest))
        assert await store.list(ArtifactListRequest()) == (key,)
        destination = tmp_path / "fetched"
        assert (
            await store.fetch(ArtifactFetch(key, destination, max_bytes=len(payload))) == manifest
        )
        assert destination.read_bytes() == payload
        assert await store.delete(ArtifactDeletionRequest(key))
        assert not await store.exists(ArtifactExistenceRequest(key))
        assert list(store.root.iterdir()) == []

    asyncio.run(check())


@pytest.mark.skipif(os.name != "nt", reason="exercises Windows MAX_PATH")
def test_local_store_round_trips_in_a_deep_directory(tmp_path: Path) -> None:
    component_length = 242 - len(str(tmp_path)) - 1
    if not 1 <= component_length <= 255:
        pytest.skip("test directory cannot accommodate the required path length")
    root = tmp_path / ("d" * component_length)
    root.mkdir()
    assert len(str(root / "k.manifest.json")) == 258
    store = LocalArtifactStore(LocalArtifactStoreConfiguration(root))
    payload = b"deep-directory artifact"
    archive = _archive(tmp_path, payload)

    async def check() -> None:
        await store.publish(ArtifactPublication("k", archive, _manifest("k", payload)))
        assert await store.delete(ArtifactDeletionRequest("k"))
        assert list(root.iterdir()) == []

    asyncio.run(check())


def test_local_store_validates_root_and_keys(tmp_path: Path) -> None:
    with pytest.raises(TypeError, match="root"):
        LocalArtifactStore(LocalArtifactStoreConfiguration(1))  # pyrefly: ignore[bad-argument-type]
    for timeout in (0, -1, float("inf"), True):
        with pytest.raises((TypeError, ValueError), match="cleanup_timeout"):
            LocalArtifactStore(LocalArtifactStoreConfiguration(tmp_path, cleanup_timeout=timeout))
    missing = LocalArtifactStore(LocalArtifactStoreConfiguration(tmp_path / "missing"))
    assert missing.root == (tmp_path / "missing").resolve()
    payload = b"data"
    with pytest.raises(SandboxArtifactError, match="not a directory"):
        asyncio.run(
            missing.publish(
                ArtifactPublication("k", _archive(tmp_path, payload), _manifest("k", payload))
            )
        )
    store = _store(tmp_path)
    with pytest.raises(ValueError, match="key"):
        asyncio.run(store.exists(ArtifactExistenceRequest("../escape")))
    with pytest.raises(TypeError, match="LocalArtifactStoreConfiguration"):
        LocalArtifactStore(tmp_path)  # pyrefly: ignore[bad-argument-type]


def test_artifact_requests_reject_invalid_fields(tmp_path: Path) -> None:
    manifest = _manifest("k", b"data")
    with pytest.raises(ValueError, match="key"):
        ArtifactPublication("../escape", tmp_path, manifest)
    with pytest.raises(TypeError, match="archive"):
        ArtifactPublication("k", "archive", manifest)  # pyrefly: ignore[bad-argument-type]
    with pytest.raises(TypeError, match="manifest"):
        ArtifactPublication("k", tmp_path, {})  # pyrefly: ignore[bad-argument-type]
    with pytest.raises(ValueError, match="key"):
        ArtifactFetch("/abs", tmp_path, max_bytes=1)
    with pytest.raises(TypeError, match="destination"):
        ArtifactFetch("k", "out", max_bytes=1)  # pyrefly: ignore[bad-argument-type]
    for limit in (True, 1.0):
        with pytest.raises(TypeError, match="max_bytes"):
            ArtifactFetch("k", tmp_path, max_bytes=limit)  # pyrefly: ignore[bad-argument-type]
    with pytest.raises(ValueError, match="max_bytes"):
        ArtifactFetch("k", tmp_path, max_bytes=-1)
    store = _store(tmp_path)
    with pytest.raises(TypeError, match="ArtifactPublication"):
        asyncio.run(store.publish(("k", tmp_path, manifest)))  # pyrefly: ignore[bad-argument-type]
    with pytest.raises(TypeError, match="ArtifactFetch"):
        asyncio.run(store.fetch(("k", tmp_path, 1)))  # pyrefly: ignore[bad-argument-type]


@settings(max_examples=40, deadline=None)
@given(
    parts=st.lists(
        st.from_regex(r"[A-Za-z0-9_](?:[A-Za-z0-9._-]{0,11}[A-Za-z0-9_-])?", fullmatch=True)
        .filter(lambda part: not part.endswith(".manifest.json"))
        .filter(lambda part: _DEVICE.match(part) is None),
        min_size=1,
        max_size=4,
    ),
    payload=st.binary(max_size=2048),
)
def test_local_store_round_trips_any_valid_key(parts: list[str], payload: bytes) -> None:
    import tempfile

    key = "/".join(parts)

    async def check(root: Path) -> None:
        store_root = root / "store"
        store_root.mkdir()
        store = LocalArtifactStore(LocalArtifactStoreConfiguration(store_root))
        await store.publish(
            ArtifactPublication(key, _archive(root, payload), _manifest(key, payload))
        )
        assert await store.exists(ArtifactExistenceRequest(key))
        assert await store.fetch(
            ArtifactFetch(key, root / "out", max_bytes=len(payload))
        ) == _manifest(key, payload)
        assert (root / "out").read_bytes() == payload
        assert await store.delete(ArtifactDeletionRequest(key))
        assert not await store.exists(ArtifactExistenceRequest(key))

    with tempfile.TemporaryDirectory() as directory:
        asyncio.run(check(Path(directory)))


def test_publication_owns_an_independent_copy_of_the_archive(tmp_path: Path) -> None:
    store = _store(tmp_path)
    payload = b"payload" * 1000
    archive = _archive(tmp_path, payload)
    asyncio.run(store.publish(ArtifactPublication("copied", archive, _manifest("copied", payload))))
    archive.write_bytes(b"changed by the caller")
    assert (store.root / "copied").read_bytes() == payload
    assert not list(store.root.glob(".a-*"))
    assert not list(store.root.glob(".m-*"))


def test_publication_races_and_failures_leave_no_partial_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _store(tmp_path)
    payload = b"payload"
    archive = _archive(tmp_path, payload)
    real_link = os.link

    async def check() -> None:
        (store.root / "archive-race").write_bytes(b"other")
        with pytest.raises(SandboxArtifactError, match="already exists"):
            await store.publish(
                ArtifactPublication("archive-race", archive, _manifest("archive-race", payload))
            )
        assert (store.root / "archive-race").read_bytes() == b"other"

        (store.root / "manifest-race.manifest.json").write_bytes(b"{}")
        with pytest.raises(SandboxArtifactError, match="already exists"):
            await store.publish(
                ArtifactPublication("manifest-race", archive, _manifest("manifest-race", payload))
            )
        assert not (store.root / "manifest-race").exists()

        def manifest_link_fails(
            source: os.PathLike[str] | str, target: os.PathLike[str] | str
        ) -> None:
            if str(target).endswith(".manifest.json"):
                raise PermissionError("denied")
            real_link(source, target)

        monkeypatch.setattr(os, "link", manifest_link_fails)
        with pytest.raises(SandboxArtifactError, match="could not store"):
            await store.publish(
                ArtifactPublication("denied", archive, _manifest("denied", payload))
            )
        assert not (store.root / "denied").exists()
        monkeypatch.setattr(os, "link", real_link)

        (store.root / "blocked").write_bytes(b"")
        with pytest.raises(SandboxArtifactError, match="could not create"):
            await store.publish(
                ArtifactPublication("blocked/k", archive, _manifest("blocked/k", payload))
            )

    asyncio.run(check())
    assert not list(store.root.rglob(".a-*"))
    assert not list(store.root.rglob(".m-*"))


def test_staging_creation_failure_preserves_unowned_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _store(tmp_path)
    payload = b"payload"
    archive = _archive(tmp_path, payload)
    collision = store.root / ".a-collision"
    collision.write_bytes(b"belongs to another publisher")
    failure = FileExistsError("no temporary names available")
    real_mkstemp = storage_module.tempfile.mkstemp

    def fail_archive_staging(*, prefix: str, dir: Path) -> tuple[int, str]:
        if prefix == ".a-":
            raise failure
        return real_mkstemp(prefix=prefix, dir=dir)

    with monkeypatch.context() as patch:
        patch.setattr(storage_module.tempfile, "mkstemp", fail_archive_staging)
        with pytest.raises(SandboxArtifactError, match="could not store") as caught:
            asyncio.run(store.publish(ArtifactPublication("k", archive, _manifest("k", payload))))

    assert caught.value.__cause__ is failure
    assert collision.read_bytes() == b"belongs to another publisher"
    assert not list(store.root.glob(".m-*"))
    assert not asyncio.run(store.exists(ArtifactExistenceRequest("k")))


def test_published_artifact_reports_staging_file_cleanup_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _store(tmp_path)
    payload = b"payload"
    archive = _archive(tmp_path, payload)
    cleanup_failure = OSError("staging file is locked")
    real_unlink = Path.unlink

    def fail_staging_removal(path: Path, *, missing_ok: bool = False) -> None:
        if path.parent == store.root and path.name.startswith(".a-"):
            raise cleanup_failure
        real_unlink(path, missing_ok=missing_ok)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", fail_staging_removal)
        with pytest.raises(
            SandboxArtifactError, match="published but staging cleanup failed"
        ) as caught:
            asyncio.run(store.publish(ArtifactPublication("k", archive, _manifest("k", payload))))

    assert caught.value.__cause__ is cleanup_failure
    assert asyncio.run(store.exists(ArtifactExistenceRequest("k")))


@pytest.mark.parametrize("failed_cleanup", ["rollback", "staging"])
def test_local_publication_preserves_primary_and_cleanup_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failed_cleanup: str
) -> None:
    store = _store(tmp_path)
    payload = b"payload"
    archive = _archive(tmp_path, payload)
    manifest_failure = PermissionError("manifest link failed")
    cleanup_failure = OSError(f"{failed_cleanup} cleanup failed")
    real_link = os.link
    real_unlink = Path.unlink

    def fail_manifest_link(source: os.PathLike[str] | str, target: os.PathLike[str] | str) -> None:
        if Path(target) == store.root / "k.manifest.json":
            raise manifest_failure
        real_link(source, target)

    def fail_cleanup(path: Path, *, missing_ok: bool = False) -> None:
        if failed_cleanup == "rollback" and path == store.root / "k":
            raise cleanup_failure
        if failed_cleanup == "staging" and path.name.startswith(".m-"):
            raise cleanup_failure
        real_unlink(path, missing_ok=missing_ok)

    with monkeypatch.context() as patch:
        patch.setattr(os, "link", fail_manifest_link)
        patch.setattr(Path, "unlink", fail_cleanup)
        with pytest.raises(ExceptionGroup) as caught:
            asyncio.run(store.publish(ArtifactPublication("k", archive, _manifest("k", payload))))
    primary, cleanup = caught.value.exceptions
    assert isinstance(primary, SandboxArtifactError)
    assert primary.__cause__ is manifest_failure
    assert isinstance(cleanup, SandboxArtifactError)
    assert cleanup.__cause__ is cleanup_failure


def test_symbolic_links_cannot_redirect_artifacts(tmp_path: Path) -> None:
    store = _store(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    try:
        (store.root / "link").symlink_to(outside, target_is_directory=True)
    except OSError as error:
        if isinstance(error, PermissionError) or getattr(error, "winerror", None) == 1314:
            pytest.skip("directory symlinks require filesystem permission or Windows privilege")
        raise
    payload = b"payload"
    (outside / "k").write_bytes(payload)
    (outside / "k.manifest.json").write_bytes(_manifest("link/k", payload).to_json())

    async def check() -> None:
        with pytest.raises(SandboxArtifactError, match="leaves the store root"):
            await store.publish(
                ArtifactPublication(
                    "link/new", _archive(tmp_path, payload), _manifest("x", payload)
                )
            )
        with pytest.raises(SandboxArtifactError, match="leaves the store root"):
            await store.publish(
                ArtifactPublication(
                    "link/new-directory/archive",
                    _archive(tmp_path, payload),
                    _manifest("link/new-directory/archive", payload),
                )
            )
        with pytest.raises(SandboxArtifactError, match="leaves the store root"):
            await store.fetch(ArtifactFetch("link/k", tmp_path / "out", max_bytes=100))
        with pytest.raises(SandboxArtifactError, match="leaves the store root"):
            await store.exists(ArtifactExistenceRequest("link/k"))
        with pytest.raises(SandboxArtifactError, match="leaves the store root"):
            await store.delete(ArtifactDeletionRequest("link/k"))

    asyncio.run(check())
    assert not (outside / "new").exists()
    assert not (outside / "new-directory").exists()
    assert (outside / "k").read_bytes() == payload
    assert (outside / "k.manifest.json").exists()


def test_delete_missing_key_does_not_remove_an_in_progress_publication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _store(tmp_path)
    payload = b"payload"
    archive = _archive(tmp_path, payload)
    published_archive = threading.Event()
    resume = threading.Event()
    real_link = os.link

    def pause_publication(source: os.PathLike[str] | str, target: os.PathLike[str] | str) -> None:
        real_link(source, target)
        if Path(target) == store.root / "race":
            published_archive.set()
            if not resume.wait(10):
                raise TimeoutError("publication did not resume")

    monkeypatch.setattr(os, "link", pause_publication)

    async def check() -> None:
        publishing = asyncio.create_task(
            store.publish(ArtifactPublication("race", archive, _manifest("race", payload)))
        )
        try:
            assert await asyncio.to_thread(published_archive.wait, 10)
            assert not await store.delete(ArtifactDeletionRequest("race"))
        finally:
            resume.set()
            await publishing
        fetched = tmp_path / "fetched"
        assert await store.fetch(
            ArtifactFetch("race", fetched, max_bytes=len(payload))
        ) == _manifest("race", payload)
        assert fetched.read_bytes() == payload

    asyncio.run(check())


def test_fetch_bounds_and_reports_damage(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = _store(tmp_path)
    payload = b"payload" * 100

    async def check() -> None:
        await store.publish(
            ArtifactPublication("k", _archive(tmp_path, payload), _manifest("k", payload))
        )
        with pytest.raises(SandboxArtifactError, match="size limit"):
            await store.fetch(ArtifactFetch("k", tmp_path / "small", max_bytes=len(payload) - 1))
        with pytest.raises(SandboxArtifactError, match="does not exist"):
            await store.fetch(ArtifactFetch("missing", tmp_path / "missing", max_bytes=10))

        record = store.root / "k.manifest.json"
        original = record.read_bytes()
        record.write_bytes(b"not json")
        with pytest.raises(SandboxArtifactError, match="malformed"):
            await store.fetch(ArtifactFetch("k", tmp_path / "malformed", max_bytes=len(payload)))

        record.write_bytes(_manifest("k", b"x").to_json())
        with pytest.raises(SandboxArtifactError, match="size limit"):
            await store.fetch(ArtifactFetch("k", tmp_path / "grown", max_bytes=10))
        assert not (tmp_path / "grown").exists() or (tmp_path / "grown").stat().st_size <= 10
        record.write_bytes(original)

        (tmp_path / "taken").write_bytes(b"")
        with pytest.raises(SandboxArtifactError, match="archive is unreadable"):
            await store.fetch(ArtifactFetch("k", tmp_path / "taken", max_bytes=len(payload)))

        real_open = Path.open

        def unreadable(path: Path, *args: object, **kwargs: object) -> object:
            if path == record:
                raise PermissionError("denied")
            return real_open(path, *args, **kwargs)  # pyrefly: ignore[no-matching-overload]

        monkeypatch.setattr(Path, "open", unreadable)
        with pytest.raises(SandboxArtifactError, match="manifest is unreadable"):
            await store.fetch(ArtifactFetch("k", tmp_path / "denied", max_bytes=len(payload)))
        monkeypatch.setattr(Path, "open", real_open)

    asyncio.run(check())


def test_delete_reports_presence_and_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _store(tmp_path)
    payload = b"payload"

    async def check() -> None:
        assert not await store.delete(ArtifactDeletionRequest("absent"))
        await store.publish(
            ArtifactPublication("k", _archive(tmp_path, payload), _manifest("k", payload))
        )
        real_unlink = Path.unlink

        def denied(path: Path, *, missing_ok: bool = False) -> None:
            if path == store.root / "k":
                raise PermissionError("denied")
            real_unlink(path, missing_ok=missing_ok)

        monkeypatch.setattr(Path, "unlink", denied)
        with pytest.raises(SandboxArtifactError, match="could not delete"):
            await store.delete(ArtifactDeletionRequest("k"))

    asyncio.run(check())


def test_copy_exclusive_enforces_its_limit(tmp_path: Path) -> None:
    source = _archive(tmp_path, b"x" * 10)
    with pytest.raises(SandboxArtifactError, match="size limit"):
        storage_module._copy_exclusive(source, tmp_path / "copy", 9)


def test_delete_claims_the_manifest_before_removing_the_archive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _store(tmp_path)
    payload = b"payload"
    archive = _archive(tmp_path, payload)
    claimed = threading.Event()
    resume = threading.Event()
    real_replace = os.replace

    def pause_after_claim(source: os.PathLike[str] | str, target: os.PathLike[str] | str) -> None:
        real_replace(source, target)
        if Path(source) == store.root / "race.manifest.json":
            claimed.set()
            if not resume.wait(10):
                raise TimeoutError("deletion did not resume")

    monkeypatch.setattr(os, "replace", pause_after_claim)

    async def check() -> None:
        manifest = _manifest("race", payload)
        await store.publish(ArtifactPublication("race", archive, manifest))
        deleting = asyncio.create_task(store.delete(ArtifactDeletionRequest("race")))
        try:
            assert await asyncio.to_thread(claimed.wait, 2)
            assert not await store.delete(ArtifactDeletionRequest("race"))
            with pytest.raises(SandboxArtifactError, match="already exists"):
                await store.publish(ArtifactPublication("race", archive, manifest))
        finally:
            resume.set()
        assert await deleting
        await store.publish(ArtifactPublication("race", archive, manifest))
        destination = tmp_path / "fetched"
        assert (
            await store.fetch(ArtifactFetch("race", destination, max_bytes=len(payload)))
            == manifest
        )
        assert destination.read_bytes() == payload

    asyncio.run(check())


def test_failed_archive_deletion_restores_the_claimed_manifest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _store(tmp_path)
    payload = b"payload"
    archive = _archive(tmp_path, payload)
    failure = PermissionError("archive is locked")
    real_unlink = Path.unlink

    async def check() -> None:
        manifest = _manifest("k", payload)
        await store.publish(ArtifactPublication("k", archive, manifest))

        def fail_archive_delete(path: Path, *, missing_ok: bool = False) -> None:
            if path == store.root / "k":
                raise failure
            real_unlink(path, missing_ok=missing_ok)

        with monkeypatch.context() as patch:
            patch.setattr(Path, "unlink", fail_archive_delete)
            with pytest.raises(SandboxArtifactError, match="could not delete") as caught:
                await store.delete(ArtifactDeletionRequest("k"))
        assert caught.value.__cause__ is failure
        destination = tmp_path / "fetched"
        assert (
            await store.fetch(ArtifactFetch("k", destination, max_bytes=len(payload))) == manifest
        )
        assert destination.read_bytes() == payload

    asyncio.run(check())


def test_completed_local_deletion_does_not_remove_a_new_publication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _store(tmp_path)
    payload = b"payload"
    archive = _archive(tmp_path, payload)
    cleanup_started = threading.Event()
    resume = threading.Event()
    real_unlink = Path.unlink

    def pause_claim_cleanup(path: Path, *, missing_ok: bool = False) -> None:
        if path.parent == store.root and path.name.startswith(".d-"):
            cleanup_started.set()
            if not resume.wait(10):
                raise TimeoutError("deletion cleanup did not resume")
        real_unlink(path, missing_ok=missing_ok)

    async def check() -> None:
        manifest = _manifest("race", payload)
        await store.publish(ArtifactPublication("race", archive, manifest))
        with monkeypatch.context() as patch:
            patch.setattr(Path, "unlink", pause_claim_cleanup)
            deleting = asyncio.create_task(store.delete(ArtifactDeletionRequest("race")))
            try:
                assert await asyncio.to_thread(cleanup_started.wait, 2)
                await store.publish(ArtifactPublication("race", archive, manifest))
            finally:
                resume.set()
            assert await deleting
        destination = tmp_path / "fetched"
        assert (
            await store.fetch(ArtifactFetch("race", destination, max_bytes=len(payload)))
            == manifest
        )
        assert destination.read_bytes() == payload

    asyncio.run(check())


def test_failed_delete_and_restore_retain_the_manifest_claim(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _store(tmp_path)
    payload = b"payload"
    archive = _archive(tmp_path, payload)
    deletion_failure = PermissionError("archive is locked")
    restoration_failure = PermissionError("manifest cannot be restored")
    real_unlink = Path.unlink
    real_link = os.link

    async def check() -> None:
        manifest = _manifest("k", payload)
        await store.publish(ArtifactPublication("k", archive, manifest))

        def fail_archive_delete(path: Path, *, missing_ok: bool = False) -> None:
            if path == store.root / "k":
                raise deletion_failure
            real_unlink(path, missing_ok=missing_ok)

        def fail_manifest_restore(
            source: os.PathLike[str] | str, target: os.PathLike[str] | str
        ) -> None:
            if Path(target) == store.root / "k.manifest.json":
                raise restoration_failure
            real_link(source, target)

        with monkeypatch.context() as patch:
            patch.setattr(Path, "unlink", fail_archive_delete)
            patch.setattr(os, "link", fail_manifest_restore)
            with pytest.raises(ExceptionGroup) as caught:
                await store.delete(ArtifactDeletionRequest("k"))
        deletion, restoration = caught.value.exceptions
        assert isinstance(deletion, SandboxArtifactError)
        assert deletion.__cause__ is deletion_failure
        assert isinstance(restoration, SandboxArtifactError)
        assert restoration.__cause__ is restoration_failure
        claims = list(store.root.glob(".d-*"))
        assert len(claims) == 1
        assert claims[0].read_bytes() == manifest.to_json()
        assert (store.root / "k").read_bytes() == payload

    asyncio.run(check())


@pytest.mark.parametrize("repeated", [False, True])
def test_cancelled_local_publication_waits_for_its_owned_worker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, repeated: bool
) -> None:
    store = _store(tmp_path)
    payload = b"payload"
    archive = _archive(tmp_path, payload)
    started = threading.Event()
    resume = threading.Event()
    original_copy = storage_module._copy_stream

    def slow_copy(reader: BinaryIO, writer: BinaryIO, limit: int | None) -> None:
        started.set()
        if not resume.wait(10):
            raise TimeoutError("copy did not resume")
        original_copy(reader, writer, limit)

    monkeypatch.setattr(storage_module, "_copy_stream", slow_copy)

    async def check() -> None:
        publication = asyncio.create_task(
            store.publish(ArtifactPublication("k", archive, _manifest("k", payload)))
        )
        try:
            assert await asyncio.to_thread(started.wait, 2)
            publication.cancel()
            await asyncio.sleep(0.05)
            assert not publication.done()
            if repeated:
                publication.cancel()
        finally:
            resume.set()
        if repeated:
            with pytest.raises(BaseExceptionGroup) as caught_group:
                await publication
            assert all(
                isinstance(error, asyncio.CancelledError) for error in caught_group.value.exceptions
            )
            cancellation = caught_group.value.exceptions[0]
        else:
            with pytest.raises(asyncio.CancelledError) as caught:
                await publication
            cancellation = caught.value
        assert any("completed after cancellation" in note for note in cancellation.__notes__)
        destination = tmp_path / "fetched"
        assert await store.fetch(
            ArtifactFetch("k", destination, max_bytes=len(payload))
        ) == _manifest("k", payload)
        assert destination.read_bytes() == payload

    asyncio.run(check())


def test_cancelled_local_publication_reports_a_bounded_unknown_outcome(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "store"
    root.mkdir()
    store = LocalArtifactStore(LocalArtifactStoreConfiguration(root, cleanup_timeout=0.05))
    payload = b"payload"
    archive = _archive(tmp_path, payload)
    started = threading.Event()
    resume = threading.Event()
    original_copy = storage_module._copy_stream

    def slow_copy(reader: BinaryIO, writer: BinaryIO, limit: int | None) -> None:
        started.set()
        if not resume.wait(10):
            raise TimeoutError("copy did not resume")
        original_copy(reader, writer, limit)

    monkeypatch.setattr(storage_module, "_copy_stream", slow_copy)

    async def check() -> None:
        publication = asyncio.create_task(
            store.publish(ArtifactPublication("k", archive, _manifest("k", payload)))
        )
        try:
            assert await asyncio.to_thread(started.wait, 2)
            publication.cancel()
            with pytest.raises(BaseExceptionGroup, match="outcome is unknown") as caught:
                await asyncio.wait_for(publication, 2)
            assert isinstance(caught.value.exceptions[0], asyncio.CancelledError)
            assert isinstance(caught.value.exceptions[1], SandboxArtifactError)
            assert store._operations
        finally:
            resume.set()
        pending = next(iter(store._operations))
        await asyncio.wait_for(asyncio.shield(pending), 2)
        await asyncio.sleep(0)
        assert not store._operations
        assert await store.exists(ArtifactExistenceRequest("k"))

    asyncio.run(check())


def test_cancelled_local_publication_preserves_a_worker_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _store(tmp_path)
    payload = b"payload"
    archive = _archive(tmp_path, payload)
    started = threading.Event()
    resume = threading.Event()
    failure = PermissionError("copy failed")

    def fail_copy(reader: BinaryIO, writer: BinaryIO, limit: int | None) -> None:
        started.set()
        if not resume.wait(10):
            raise TimeoutError("copy did not resume")
        raise failure

    monkeypatch.setattr(storage_module, "_copy_stream", fail_copy)

    async def check() -> None:
        publication = asyncio.create_task(
            store.publish(ArtifactPublication("k", archive, _manifest("k", payload)))
        )
        try:
            assert await asyncio.to_thread(started.wait, 2)
            publication.cancel()
            await asyncio.sleep(0)
        finally:
            resume.set()
        with pytest.raises(BaseExceptionGroup) as caught:
            await publication
        cancelled, operation = caught.value.exceptions
        assert isinstance(cancelled, asyncio.CancelledError)
        assert isinstance(operation, SandboxArtifactError)
        assert operation.__cause__ is failure
        assert not await store.exists(ArtifactExistenceRequest("k"))

    asyncio.run(check())


def test_copy_exclusive_does_not_create_destination_for_missing_source(tmp_path: Path) -> None:
    destination = tmp_path / "copy"
    with pytest.raises(FileNotFoundError):
        storage_module._copy_exclusive(tmp_path / "missing", destination, None)
    assert not destination.exists()


class _BrokenStore(ArtifactStore):
    def __init__(self, inner: ArtifactStore, flaw: str) -> None:
        self.inner = inner
        self.flaw = flaw

    @override
    async def publish(self, publication: ArtifactPublication, /) -> None:
        key = publication.key
        archive = publication.archive
        manifest = publication.manifest
        if self.flaw == "overwrite" and await self.inner.exists(ArtifactExistenceRequest(key)):
            return
        await self.inner.publish(ArtifactPublication(key, archive, manifest))

    @override
    async def fetch(self, retrieval: ArtifactFetch, /) -> ArtifactManifest:
        key = retrieval.key
        destination = retrieval.destination
        max_bytes = retrieval.max_bytes
        if self.flaw == "cleanup-cancelled":
            raise asyncio.CancelledError
        if self.flaw == "overwrite-destination" and await asyncio.to_thread(destination.exists):
            await asyncio.to_thread(destination.unlink)
        if self.flaw == "damage-destination" and await asyncio.to_thread(destination.exists):
            await asyncio.to_thread(destination.write_bytes, b"damaged")
            raise SandboxArtifactError("injected fetch failure")
        if self.flaw == "unbounded":
            max_bytes = 1 << 30
        if self.flaw == "missing-ok" and not await self.inner.exists(ArtifactExistenceRequest(key)):
            await asyncio.to_thread(destination.write_bytes, b"")
            return _manifest(key, b"")
        manifest = await self.inner.fetch(ArtifactFetch(key, destination, max_bytes=max_bytes))
        if self.flaw == "manifest":
            return _manifest(key, b"other")
        if self.flaw == "drop-signature":
            return replace(manifest, signature=None)
        if self.flaw == "archive":
            await asyncio.to_thread(destination.write_bytes, b"other")
        return manifest

    @override
    async def exists(self, request: ArtifactExistenceRequest, /) -> bool:
        if not isinstance(request, ArtifactExistenceRequest):
            raise TypeError("request must be an ArtifactExistenceRequest")
        key = request.key
        if self.flaw == "always":
            return True
        if self.flaw in ("never", "cleanup-failure", "cleanup-missing"):
            return False
        if self.flaw == "sticky" and getattr(self, "deleted", False):
            return True
        return await self.inner.exists(ArtifactExistenceRequest(key))

    @override
    async def delete(self, request: ArtifactDeletionRequest, /) -> bool:
        key = request.key
        if self.flaw in ("cleanup-failure", "cleanup-cancelled"):
            raise SandboxArtifactError("injected cleanup failure")
        self.deleted = True
        existed = await self.inner.delete(ArtifactDeletionRequest(key))
        if self.flaw in ("silent-delete", "cleanup-missing"):
            return False
        if self.flaw == "phantom-delete":
            return True
        return existed


@pytest.mark.parametrize(
    ("flaw", "message"),
    [
        ("always", "fresh key"),
        ("never", "published key was reported as missing"),
        ("overwrite", "existing key did not fail"),
        ("manifest", "fetched manifest differs"),
        ("drop-signature", "fetched manifest differs"),
        ("archive", "fetched archive differs"),
        ("overwrite-destination", "existing destination did not fail"),
        ("damage-destination", "existing destination was modified"),
        ("unbounded", "beyond max_bytes"),
        ("missing-ok", "missing key did not fail"),
        ("silent-delete", "reported no artifact"),
        ("sticky", "deleted key was reported as existing"),
        ("phantom-delete", "missing key reported an artifact"),
    ],
)
def test_conformance_check_detects_contract_violations(
    flaw: str, message: str, tmp_path: Path
) -> None:
    store = _BrokenStore(_store(tmp_path), flaw)
    work = tmp_path / "work"
    work.mkdir()
    with pytest.raises(ConformanceError, match=message):
        asyncio.run(check_artifact_store(ArtifactStoreCheck(store, work)))


@pytest.mark.parametrize(
    ("flaw", "failure_type", "cleanup_type"),
    [
        ("cleanup-failure", ConformanceError, SandboxArtifactError),
        ("cleanup-cancelled", asyncio.CancelledError, SandboxArtifactError),
        ("cleanup-missing", ConformanceError, ConformanceError),
    ],
)
def test_conformance_preserves_operation_and_cleanup_failures(
    flaw: str,
    failure_type: type[BaseException],
    cleanup_type: type[BaseException],
    tmp_path: Path,
) -> None:
    store = _BrokenStore(_store(tmp_path), flaw)
    work = tmp_path / "work"
    work.mkdir()
    with pytest.raises(BaseExceptionGroup) as caught:
        asyncio.run(check_artifact_store(ArtifactStoreCheck(store, work)))
    assert len(caught.value.exceptions) == 2
    assert isinstance(caught.value.exceptions[0], failure_type)
    assert isinstance(caught.value.exceptions[1], cleanup_type)


def test_conformance_check_requires_a_store(tmp_path: Path) -> None:
    with pytest.raises(TypeError, match="ArtifactStore"):
        asyncio.run(check_artifact_store(ArtifactStoreCheck(object(), tmp_path)))  # pyrefly: ignore[bad-argument-type]


def test_events_are_immutable_and_validated() -> None:
    detail = {"key": "k"}
    event = SandboxEvent(EventKind.ARTIFACT_PUBLISHED, "s", "fake", detail=detail)
    detail["key"] = "changed"
    assert event.detail["key"] == "k"
    with pytest.raises(TypeError):
        event.detail["key"] = "x"  # pyrefly: ignore[unsupported-operation]
    assert not event.is_warning
    assert SandboxEvent(EventKind.TERMINATION_UNKNOWN, "s", "fake").is_warning
    with pytest.raises(TypeError, match="EventKind"):
        SandboxEvent("sandbox.created", "s", "fake")  # pyrefly: ignore[bad-argument-type]
    with pytest.raises(TypeError, match="mapping"):
        SandboxEvent(EventKind.SANDBOX_CREATED, "s", "fake", detail=[])  # pyrefly: ignore[bad-argument-type]


def test_logging_sink_levels_and_structured_extra(caplog: pytest.LogCaptureFixture) -> None:
    with pytest.raises(TypeError, match=r"logging\.Logger"):
        LoggingEventSinkConfiguration("isolattice")  # pyrefly: ignore[bad-argument-type]
    with pytest.raises(TypeError, match="LoggingEventSinkConfiguration"):
        LoggingEventSink("isolattice")  # pyrefly: ignore[bad-argument-type]
    sink = LoggingEventSink()
    with caplog.at_level(logging.INFO, logger="isolattice"):
        sink.emit(SandboxEvent(EventKind.SANDBOX_CREATED, "s1", "fake"))
        sink.emit(
            SandboxEvent(
                EventKind.SANDBOX_CLEANUP_FAILED, "s1", "fake", "e1", detail={"b": 2, "a": 1}
            )
        )
    first, second = caplog.records
    assert first.levelno == logging.INFO
    assert first.getMessage() == "sandbox.created sandbox=s1 execution=- backend=fake "
    assert second.levelno == logging.WARNING
    assert second.getMessage().endswith("execution=e1 backend=fake a=1 b=2")
    assert second.isolattice_event.execution_id == "e1"  # pyrefly: ignore[missing-attribute]
    custom = logging.getLogger("custom-isolattice-test")
    with caplog.at_level(logging.INFO, logger="custom-isolattice-test"):
        LoggingEventSink(LoggingEventSinkConfiguration(custom)).emit(
            SandboxEvent(EventKind.SANDBOX_CLOSED, "s", "fake")
        )
    assert caplog.records[-1].name == "custom-isolattice-test"


def test_subprocess_runner_pipes_and_validates() -> None:
    async def check() -> None:
        runner: CommandRunner = SubprocessRunner()
        with pytest.raises(ValueError, match="argv"):
            await runner.spawn(CommandRequest([], stdin=False))
        process = await runner.spawn(
            CommandRequest(
                [sys.executable, "-c", "import sys; print(sys.stdin.read().upper())"], stdin=True
            )
        )
        stdout, stderr = await process.communicate(b"hello")
        assert (process.returncode, stdout.strip(), stderr) == (0, b"HELLO", b"")
        process = await runner.spawn(
            CommandRequest(
                [sys.executable, "-c", "import sys; print(repr(sys.stdin.read()))"], stdin=False
            )
        )
        stdout, _ = await process.communicate()
        assert stdout.strip() == b"''"

    asyncio.run(check())
