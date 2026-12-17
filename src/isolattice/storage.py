"""Pluggable storage for sealed snapshot and checkpoint archives.

Isolattice computes every manifest itself and re-verifies the archive's size and
SHA-256 after each fetch, so a store keeps bytes but never vouches for integrity.
"""

from __future__ import annotations

import asyncio
import logging
import os
import tempfile
from abc import abstractmethod
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from pathlib import Path
from typing import TYPE_CHECKING, ClassVar, override

from ._async import raise_combined, raise_with_cleanup, wait_until
from .contracts import ExtensionPoint
from .errors import SandboxArtifactError, SandboxCapabilityError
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

if TYPE_CHECKING:
    from collections.abc import Callable
    from typing import BinaryIO

__all__ = [
    "ArtifactFetch",
    "ArtifactPublication",
    "ArtifactSigner",
    "ArtifactSigningRequest",
    "ArtifactStore",
    "ArtifactVerifier",
    "LocalArtifactStore",
    "LocalArtifactStoreConfiguration",
    "SignatureVerification",
]

_COPY_SIZE = 1024 * 1024
MAX_LISTED_ARTIFACTS = 100_000
"""The most keys :meth:`ArtifactStore.list` returns before refusing the listing."""
_BINARY = getattr(os, "O_BINARY", 0)
_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class ArtifactPublication:
    """A request to store a complete archive and its manifest under a new key.

    Attributes:
        key: The validated artifact key.
        archive: A local, complete archive file the store may read or link.
        manifest: The integrity record to keep with the archive.

    Raises:
        TypeError: If a field has the wrong type.
        ValueError: If the key is invalid.
    """

    key: str
    archive: Path
    manifest: ArtifactManifest

    def __post_init__(self) -> None:
        validate_artifact_key(self.key)
        if not isinstance(self.archive, Path):
            raise TypeError("archive must be a pathlib.Path")
        if not isinstance(self.manifest, ArtifactManifest):
            raise TypeError("manifest must be an ArtifactManifest")


@dataclass(frozen=True, slots=True)
class ArtifactFetch:
    """A request to copy a stored archive to a new local file.

    Attributes:
        key: The validated artifact key.
        destination: A path that does not exist yet; the store creates it exclusively.
        max_bytes: Refuse archives or manifests that declare more bytes.

    Raises:
        TypeError: If a field has the wrong type.
        ValueError: If the key is invalid or ``max_bytes`` is negative.
    """

    key: str
    destination: Path
    max_bytes: int

    def __post_init__(self) -> None:
        validate_artifact_key(self.key)
        if not isinstance(self.destination, Path):
            raise TypeError("destination must be a pathlib.Path")
        if type(self.max_bytes) is not int:
            raise TypeError("max_bytes must be an integer")
        if self.max_bytes < 0:
            raise ValueError("max_bytes must not be negative")


@dataclass(frozen=True, slots=True)
class SignatureVerification:
    """A canonical manifest payload and the signature to check against it.

    Raises:
        TypeError: If ``payload`` or ``signature`` is not ``bytes``.
    """

    payload: bytes
    signature: bytes = dataclass_field(repr=False)

    def __post_init__(self) -> None:
        if type(self.payload) is not bytes or type(self.signature) is not bytes:
            raise TypeError("payload and signature must be bytes")


@dataclass(frozen=True, slots=True)
class ArtifactSigningRequest:
    """A canonical manifest payload to sign.

    Attributes:
        payload: The exact bytes to sign; signers must not alter them.

    Raises:
        TypeError: If ``payload`` is not ``bytes``.
    """

    payload: bytes

    def __post_init__(self) -> None:
        if type(self.payload) is not bytes:
            raise TypeError("payload must be bytes")


@dataclass(frozen=True, slots=True)
class LocalArtifactStoreConfiguration:
    """Configuration for :class:`LocalArtifactStore`.

    Attributes:
        root: Existing directory owned by trusted principals; normalized to a ``Path``.
        cleanup_timeout: Seconds to wait for cancelled filesystem I/O to settle.

    Raises:
        TypeError: If ``root`` is not a path or ``cleanup_timeout`` is not a number.
        ValueError: If ``cleanup_timeout`` is not finite and positive.
    """

    root: str | os.PathLike[str]
    cleanup_timeout: float = 30.0

    def __post_init__(self) -> None:
        if not isinstance(self.root, (str, os.PathLike)):
            raise TypeError("root must be a path")
        _positive_number(self.cleanup_timeout, "cleanup_timeout")
        object.__setattr__(self, "root", Path(self.root))
        object.__setattr__(self, "cleanup_timeout", float(self.cleanup_timeout))


class ArtifactStore(ExtensionPoint):
    """Durable storage for archives and their manifests, addressed by artifact key.

    Implementations must refuse to overwrite an existing key, make an archive
    visible only together with its manifest, and bound every fetch. Keys are
    validated with :func:`isolattice.validate_artifact_key` before they arrive.
    The runtime treats every fetched byte as untrusted. Use
    :func:`isolattice.testing.check_artifact_store` to verify an implementation.
    Contract version 4 passes one request object to every operation; each method
    must raise ``TypeError`` for any other argument.
    """

    contract_version: ClassVar[int] = 4

    @abstractmethod
    async def publish(self, request: ArtifactPublication, /) -> None:
        """Store a complete archive and its manifest under a new key.

        Raises:
            SandboxArtifactError: If the key exists or the archive cannot be stored.
        """

    @abstractmethod
    async def fetch(self, request: ArtifactFetch, /) -> ArtifactManifest:
        """Copy a stored archive to a new local file and return its stored manifest.

        Returns:
            The manifest stored with the archive, which the runtime re-verifies.

        Raises:
            SandboxArtifactError: If the key is absent, oversized or unreadable.
        """

    @abstractmethod
    async def exists(self, request: ArtifactExistenceRequest, /) -> bool:
        """Report whether a complete artifact is stored under ``request.key``."""

    @abstractmethod
    async def delete(self, request: ArtifactDeletionRequest, /) -> bool:
        """Delete an artifact and its manifest.

        Returns:
            ``True`` when an artifact was deleted and ``False`` when none existed.
        """

    async def list(self, request: ArtifactListRequest, /) -> tuple[str, ...]:
        """Return the keys of complete artifacts that start with ``request.prefix``.

        Only keys whose manifest is published are listed. Implementations must
        refuse listings longer than :data:`MAX_LISTED_ARTIFACTS`.

        Raises:
            SandboxCapabilityError: The store cannot list its artifacts.
            SandboxArtifactError: The listing failed or is too long.
        """
        if not isinstance(request, ArtifactListRequest):
            raise TypeError("request must be an ArtifactListRequest")
        raise SandboxCapabilityError(f"{type(self).__name__} cannot list artifacts")


class ArtifactSigner(ExtensionPoint):
    """Asynchronously sign canonical artifact manifest payloads.

    Contract version 3 passes one :class:`ArtifactSigningRequest` to ``sign``.
    """

    contract_version: ClassVar[int] = 3

    @property
    @abstractmethod
    def algorithm(self) -> str:
        """The stable algorithm identifier written into each signature."""

    @property
    @abstractmethod
    def key_id(self) -> str:
        """The caller-assigned identifier of the signing key."""

    @abstractmethod
    async def sign(self, request: ArtifactSigningRequest, /) -> bytes:
        """Sign ``request.payload`` without mutating it.

        Implementations must raise ``TypeError`` when ``request`` is not an
        :class:`ArtifactSigningRequest`.
        """


class ArtifactVerifier(ExtensionPoint):
    """Verify artifact signatures using caller-configured trusted key material.

    Contract version 3 passes one :class:`SignatureVerification` to ``verify``.
    """

    contract_version: ClassVar[int] = 3

    @property
    @abstractmethod
    def algorithm(self) -> str:
        """The stable algorithm identifier this verifier accepts."""

    @property
    @abstractmethod
    def key_id(self) -> str:
        """The caller-assigned identifier of the trusted verification key."""

    @abstractmethod
    async def verify(self, request: SignatureVerification, /) -> bool:
        """Return whether the signature authenticates the canonical payload."""


def _copy_stream(reader: BinaryIO, writer: BinaryIO, limit: int | None) -> None:
    copied = 0
    while block := reader.read(_COPY_SIZE):
        copied += len(block)
        if limit is not None and copied > limit:
            raise SandboxArtifactError("stored artifact exceeds its size limit")
        writer.write(block)
    writer.flush()
    os.fsync(writer.fileno())


def _copy_exclusive(source: Path, destination: Path, limit: int | None) -> None:
    with source.open("rb") as reader:
        descriptor = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _BINARY, 0o600)
        with os.fdopen(descriptor, "wb") as writer:
            _copy_stream(reader, writer, limit)


class LocalArtifactStore(ArtifactStore):
    """Store artifacts as files below one existing directory.

    ``key`` ``runs/42/workspace.tar`` is stored at ``<root>/runs/42/workspace.tar``
    with its manifest beside it. Publication links complete files into place so
    a concurrent publisher of the same key fails instead of replacing it.
    """

    def __init__(self, configuration: LocalArtifactStoreConfiguration, /) -> None:
        """Use the configured root, which must be a directory when artifacts are stored.

        Raises:
            TypeError: If ``configuration`` is not a ``LocalArtifactStoreConfiguration``.
        """
        if not isinstance(configuration, LocalArtifactStoreConfiguration):
            raise TypeError("configuration must be a LocalArtifactStoreConfiguration")
        self._root = Path(configuration.root).resolve()
        self._cleanup_timeout = configuration.cleanup_timeout
        self._operations: set[asyncio.Task[object]] = set()

    @property
    def root(self) -> Path:
        """The resolved directory that contains every stored artifact."""
        return self._root

    def _paths(self, key: str) -> tuple[Path, Path]:
        validate_artifact_key(key)
        archive = self._root.joinpath(*key.split("/"))
        return archive, archive.with_name(archive.name + MANIFEST_SUFFIX)

    def _require_root(self) -> None:
        if not self._root.is_dir():
            raise SandboxArtifactError(f"artifact store root {self._root} is not a directory")

    def _contained(self, path: Path) -> None:
        # Reject pre-existing links outside the root; store directories must be trusted.
        if not path.resolve().is_relative_to(self._root):
            raise SandboxArtifactError(f"artifact path {path} leaves the store root")

    def _publish(self, key: str, archive: Path, manifest: ArtifactManifest) -> None:
        self._require_root()
        final, record = self._paths(key)
        self._contained(final.parent)
        try:
            final.parent.mkdir(parents=True, exist_ok=True)
        except OSError as error:
            raise SandboxArtifactError(
                f"could not create artifact directory for {key!r}"
            ) from error
        self._contained(final.parent)
        staged: Path | None = None
        staged_record: Path | None = None
        linking = False
        archive_linked = False
        published = False
        failure: BaseException | None = None
        cleanup_errors: list[BaseException] = []
        try:
            manifest_data = manifest.to_json()
            descriptor, name = tempfile.mkstemp(prefix=".m-", dir=final.parent)
            staged_record = Path(name)
            with os.fdopen(descriptor, "wb") as file:
                file.write(manifest_data)
                file.flush()
                os.fsync(file.fileno())
            with archive.open("rb") as reader:
                descriptor, name = tempfile.mkstemp(prefix=".a-", dir=final.parent)
                staged = Path(name)
                with os.fdopen(descriptor, "wb") as writer:
                    _copy_stream(reader, writer, None)
            # Linking refuses to replace a concurrently published key, unlike rename;
            # the manifest is linked last so it only ever names a complete archive.
            linking = True
            os.link(staged, final)
            archive_linked = True
            os.link(staged_record, record)
            published = True
        except BaseException as error:
            if isinstance(error, FileExistsError) and linking:
                failure = SandboxArtifactError(f"artifact {key!r} already exists")
                failure.__cause__ = error
            elif isinstance(error, OSError):
                failure = SandboxArtifactError(f"could not store artifact {key!r}")
                failure.__cause__ = error
            else:
                failure = error
            if archive_linked and not published:
                try:
                    final.unlink(missing_ok=True)
                except OSError as cleanup_error:
                    rollback = SandboxArtifactError(f"could not roll back artifact {key!r}")
                    rollback.__cause__ = cleanup_error
                    cleanup_errors.append(rollback)
        finally:
            for path in (staged, staged_record):
                if path is None:
                    continue
                try:
                    path.unlink(missing_ok=True)
                except OSError as cleanup_error:
                    if published:
                        message = f"artifact {key!r} was published but staging cleanup failed"
                    else:
                        message = f"could not clean staging for artifact {key!r}"
                    cleanup = SandboxArtifactError(message)
                    cleanup.__cause__ = cleanup_error
                    cleanup_errors.append(cleanup)
        if failure is not None:
            raise_with_cleanup("artifact publication and cleanup failed", failure, *cleanup_errors)
        raise_combined("artifact staging cleanup failed", *cleanup_errors)

    def _fetch(self, key: str, destination: Path, max_bytes: int) -> ArtifactManifest:
        final, record = self._paths(key)
        if not record.is_file():
            raise SandboxArtifactError(f"artifact {key!r} does not exist")
        self._contained(record)
        self._contained(final)
        try:
            with record.open("rb") as file:
                raw = file.read(MAX_MANIFEST_BYTES + 1)
            manifest = ArtifactManifest.from_json(raw)
        except OSError as error:
            raise SandboxArtifactError(f"artifact {key!r} manifest is unreadable") from error
        except ValueError as error:
            raise SandboxArtifactError(f"artifact {key!r} manifest is malformed") from error
        if manifest.size > max_bytes:
            raise SandboxArtifactError("stored artifact exceeds its size limit")
        try:
            _copy_exclusive(final, destination, max_bytes)
        except OSError as error:
            raise SandboxArtifactError(f"artifact {key!r} archive is unreadable") from error
        return manifest

    def _delete(self, key: str) -> bool:
        final, record = self._paths(key)
        self._contained(final)
        self._contained(record)
        try:
            descriptor, claim_name = tempfile.mkstemp(prefix=".d-", dir=record.parent)
        except FileNotFoundError:
            return False
        except OSError as error:
            raise SandboxArtifactError(f"could not delete artifact {key!r}") from error
        claim = Path(claim_name)
        try:
            os.close(descriptor)
        except OSError as error:
            failure = SandboxArtifactError(f"could not close deletion claim for {key!r}")
            failure.__cause__ = error
            cleanup_error: BaseException | None = None
            try:
                claim.unlink()
            except OSError as cleanup:
                cleanup_error = SandboxArtifactError(f"could not clean deletion claim for {key!r}")
                cleanup_error.__cause__ = cleanup
            raise_with_cleanup("artifact deletion and cleanup failed", failure, cleanup_error)
        try:
            record.replace(claim)
        except OSError as error:
            cleanup_error: BaseException | None = None
            try:
                claim.unlink(missing_ok=True)
            except OSError as cleanup:
                cleanup_error = SandboxArtifactError(f"could not clean deletion claim for {key!r}")
                cleanup_error.__cause__ = cleanup
            if isinstance(error, FileNotFoundError) and cleanup_error is None:
                return False
            failure = SandboxArtifactError(f"could not claim artifact {key!r} for deletion")
            failure.__cause__ = error
            raise_with_cleanup("artifact deletion and cleanup failed", failure, cleanup_error)
        try:
            final.unlink(missing_ok=True)
        except OSError as error:
            failure = SandboxArtifactError(f"could not delete artifact {key!r}")
            failure.__cause__ = error
            try:
                os.link(claim, record)
            except OSError as restore:
                recovery = SandboxArtifactError(
                    f"could not restore the manifest for {key!r}; claim retained at {claim}"
                )
                recovery.__cause__ = restore
                raise_with_cleanup("artifact deletion and recovery failed", failure, recovery)
            try:
                claim.unlink()
            except OSError as cleanup:
                cleanup_error = SandboxArtifactError(f"could not clean deletion claim for {key!r}")
                cleanup_error.__cause__ = cleanup
                raise_with_cleanup("artifact deletion and cleanup failed", failure, cleanup_error)
            raise failure from error
        try:
            claim.unlink()
        except OSError as error:
            raise SandboxArtifactError(
                f"artifact {key!r} was deleted but its deletion claim could not be removed"
            ) from error
        return True

    def _list(self, prefix: str) -> tuple[str, ...]:
        self._require_root()
        keys: list[str] = []
        try:
            for directory, _, files in os.walk(self._root):
                base = Path(directory).relative_to(self._root)
                for name in files:
                    if not name.endswith(MANIFEST_SUFFIX) or name.startswith("."):
                        continue
                    key = (base / name.removesuffix(MANIFEST_SUFFIX)).as_posix()
                    try:
                        validate_artifact_key(key)
                    except ValueError:
                        continue
                    if key.startswith(prefix):
                        keys.append(key)
                        if len(keys) > MAX_LISTED_ARTIFACTS:
                            raise SandboxArtifactError(
                                f"more than {MAX_LISTED_ARTIFACTS} artifacts match the prefix"
                            )
        except OSError as error:
            raise SandboxArtifactError("could not list the artifact store") from error
        return tuple(sorted(keys))

    def _exists(self, key: str) -> bool:
        _, record = self._paths(key)
        self._contained(record)
        return record.is_file()

    def _late_operation_done(self, task: asyncio.Task[object]) -> None:
        self._operations.discard(task)
        try:
            task.result()
        except BaseException as error:
            _LOGGER.error("Late local artifact operation failed: %s", type(error).__name__)
        else:
            _LOGGER.warning("Local artifact operation completed after its cancellation deadline")

    async def _run[T](self, operation: str, callback: Callable[[], T]) -> T:
        task = asyncio.create_task(asyncio.to_thread(callback))
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError as cancelled:
            self._operations.add(task)
            deadline = asyncio.get_running_loop().time() + self._cleanup_timeout
            interrupted = await wait_until(task, deadline)
            if not task.done():
                task.add_done_callback(self._late_operation_done)
                unknown = SandboxArtifactError(
                    f"local artifact {operation} outcome is unknown after cancellation"
                )
                raise_with_cleanup(
                    "local artifact operation outcome is unknown", cancelled, unknown, interrupted
                )
            self._operations.discard(task)
            try:
                task.result()
            except BaseException as failure:
                raise_with_cleanup(
                    "local artifact operation and cancellation failed",
                    cancelled,
                    failure,
                    interrupted,
                )
            cancelled.add_note(
                f"local artifact {operation} completed after cancellation; its side effects remain"
            )
            raise_with_cleanup("local artifact operation was cancelled", cancelled, interrupted)

    @override
    async def publish(self, request: ArtifactPublication, /) -> None:
        """Copy the archive below the root, then publish its manifest."""
        if not isinstance(request, ArtifactPublication):
            raise TypeError("request must be an ArtifactPublication")
        await self._run(
            "publication",
            lambda: self._publish(request.key, request.archive, request.manifest),
        )

    @override
    async def fetch(self, request: ArtifactFetch, /) -> ArtifactManifest:
        """Copy the stored archive to the destination without exceeding ``max_bytes``."""
        if not isinstance(request, ArtifactFetch):
            raise TypeError("request must be an ArtifactFetch")
        return await self._run(
            "fetch",
            lambda: self._fetch(request.key, request.destination, request.max_bytes),
        )

    @override
    async def exists(self, request: ArtifactExistenceRequest, /) -> bool:
        """Report whether the manifest, and therefore the archive, is published."""
        if not isinstance(request, ArtifactExistenceRequest):
            raise TypeError("request must be an ArtifactExistenceRequest")
        return await self._run("exists check", lambda: self._exists(request.key))

    @override
    async def delete(self, request: ArtifactDeletionRequest, /) -> bool:
        """Remove the manifest first so a concurrent fetch never sees a lone archive."""
        if not isinstance(request, ArtifactDeletionRequest):
            raise TypeError("request must be an ArtifactDeletionRequest")
        return await self._run("deletion", lambda: self._delete(request.key))

    @override
    async def list(self, request: ArtifactListRequest, /) -> tuple[str, ...]:
        """List published manifests below the root; links are not followed."""
        if not isinstance(request, ArtifactListRequest):
            raise TypeError("request must be an ArtifactListRequest")
        return await self._run("listing", lambda: self._list(request.prefix))
