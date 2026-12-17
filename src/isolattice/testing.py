"""Conformance checks for user-supplied extension implementations.

The checks are plain coroutines with no test-framework dependency, so they run
under pytest, unittest or a deployment health check.
"""

from __future__ import annotations

import hashlib
import uuid
from typing import TYPE_CHECKING

from ._async import raise_with_cleanup
from .configuration import ConfigurationProvider, PolicyValidator
from .errors import SandboxArtifactError, SandboxCapabilityError
from .models import ArtifactKind, ArtifactManifest, ArtifactSignature, OutputChunk, SandboxPolicy
from .observability import RedactionRequest, Redactor
from .resolution import BackendResolver, Candidate, ResolutionRequest
from .storage import ArtifactFetch, ArtifactPublication, ArtifactStore

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Iterable, Mapping
    from pathlib import Path

__all__ = [
    "ConformanceError",
    "check_artifact_store",
    "check_authenticator",
    "check_backend_resolver",
    "check_configuration_provider",
    "check_placement_strategy",
    "check_policy_validator",
    "check_redactor",
]


class ConformanceError(AssertionError):
    """An extension implementation violated its documented contract."""


def check_placement_strategy(strategy: object, *, rounds: int = 8) -> None:
    """Verify that a remote ``PlacementStrategy`` returns permutations of its input.

    The check calls ``strategy.order`` ``rounds`` times on synthetic loopback
    candidates with different loads and latencies, including an empty and a
    single-candidate list, and requires each result to contain exactly the
    candidates it was given. It needs the ``isolattice[remote]`` extra.

    Args:
        strategy: The ``isolattice.remote.PlacementStrategy`` under test.
        rounds: How many times to order each candidate list.

    Raises:
        TypeError: If ``strategy`` is not a ``PlacementStrategy``.
        ConformanceError: If an order is not a permutation of its candidates.
    """
    from .remote import EndpointStatus, PlacementStrategy, RemoteEndpoint

    if not isinstance(strategy, PlacementStrategy):
        raise TypeError("strategy must be a PlacementStrategy")
    statuses = tuple(
        EndpointStatus(
            RemoteEndpoint(f"http://127.0.0.1:{8000 + index}", "conformance-token"),
            index,
            sessions,
            8,
            latency,
        )
        for index, (sessions, latency) in enumerate(((3, 0.02), (0, 0.5), (7, 0.001), (3, 0.02)))
    )
    for candidates in ((), statuses[:1], statuses, statuses[1:], tuple(reversed(statuses))):
        for _ in range(rounds):
            ordered = list(strategy.order(candidates))
            if sorted(map(id, ordered)) != sorted(map(id, candidates)):
                raise ConformanceError("order did not return a permutation of its candidates")


async def check_authenticator(
    authenticator: object, valid: Mapping[str, str], invalid: Iterable[str]
) -> None:
    """Verify that a remote ``Authenticator`` maps tokens to their owners.

    Every token in ``valid`` must authenticate, repeatedly, as exactly its owner,
    which must be a string of 1 to 128 characters. Every token in ``invalid``, plus
    a random token and each valid token with its last character changed, must
    return ``None``. It needs the ``isolattice[remote]`` extra.

    Args:
        authenticator: The ``isolattice.remote.Authenticator`` under test.
        valid: Mapping of currently valid tokens to their expected owners.
        invalid: Tokens that must be rejected, such as expired or revoked ones.

    Raises:
        TypeError: If ``authenticator`` is not an ``Authenticator``.
        ValueError: If ``valid`` is empty.
        ConformanceError: If a token maps to the wrong owner or is not rejected.
    """
    from .remote import Authenticator

    if not isinstance(authenticator, Authenticator):
        raise TypeError("authenticator must be an Authenticator")
    if not valid:
        raise ValueError("at least one valid token is required")
    rejected = [*invalid, uuid.uuid4().hex * 2]
    for token, owner in valid.items():
        if not isinstance(owner, str) or not 1 <= len(owner) <= 128:
            raise ValueError("expected owners must be strings of 1 to 128 characters")
        for _ in range(2):
            if await authenticator.authenticate(token) != owner:
                raise ConformanceError("a valid token did not authenticate as its owner")
        changed = token[:-1] + ("A" if token[-1:] != "A" else "B")
        if changed not in valid:
            rejected.append(changed)
    for token in rejected:
        if await authenticator.authenticate(token) is not None:
            raise ConformanceError("an invalid token was authenticated")


def check_policy_validator(
    validator: object, *, admitted: Iterable[SandboxPolicy], refused: Iterable[SandboxPolicy]
) -> None:
    """Verify that a ``PolicyValidator`` admits and refuses policies consistently.

    Each policy in ``admitted`` must pass twice, and each policy in ``refused`` must
    raise ``SandboxCapabilityError`` twice, so the decision is deterministic.

    Raises:
        TypeError: If ``validator`` is not a ``PolicyValidator``.
        ValueError: If no policies are given.
        ConformanceError: If a decision differs from the expectation.
    """
    if not isinstance(validator, PolicyValidator):
        raise TypeError("validator must be a PolicyValidator")
    accepted, rejected = tuple(admitted), tuple(refused)
    if not accepted and not rejected:
        raise ValueError("at least one admitted or refused policy is required")
    for policy in accepted:
        for _ in range(2):
            try:
                validator.validate(policy)
            except SandboxCapabilityError as error:
                raise ConformanceError("an admissible policy was refused") from error
    for policy in rejected:
        for _ in range(2):
            try:
                validator.validate(policy)
            except SandboxCapabilityError:
                continue
            raise ConformanceError("a refused policy did not raise SandboxCapabilityError")


async def check_configuration_provider(provider: object) -> None:
    """Verify that a ``ConfigurationProvider`` serves exactly the policies it names.

    ``names()`` must return unique strings in a stable order, each name must
    resolve to a ``SandboxPolicy``, and an undefined name must raise ``KeyError``.

    Raises:
        TypeError: If ``provider`` is not a ``ConfigurationProvider``.
        ConformanceError: If the provider violates its contract.
    """
    if not isinstance(provider, ConfigurationProvider):
        raise TypeError("provider must be a ConfigurationProvider")
    names = await provider.names()
    if not isinstance(names, tuple) or not all(isinstance(name, str) for name in names):
        raise ConformanceError("names() must return a tuple of strings")
    if len(set(names)) != len(names) or await provider.names() != names:
        raise ConformanceError("names() must be unique and stable")
    for name in names:
        if not isinstance(await provider.policy(name), SandboxPolicy):
            raise ConformanceError(f"policy {name!r} is not a SandboxPolicy")
    missing = f"undefined-{uuid.uuid4().hex}"
    try:
        await provider.policy(missing)
    except KeyError:
        return
    raise ConformanceError("an undefined policy name did not raise KeyError")


async def check_backend_resolver(
    resolver: object, policy: SandboxPolicy, candidates: Iterable[Candidate]
) -> None:
    """Verify that a ``BackendResolver`` only chooses among its candidates.

    The resolver must, twice, return one of the candidates' backends (by
    identity) or raise ``SandboxCapabilityError``, and must refuse an empty
    candidate list.

    Raises:
        TypeError: If ``resolver`` is not a ``BackendResolver``.
        ConformanceError: If the resolver chose an unknown backend or accepted no
            candidates.
    """
    if not isinstance(resolver, BackendResolver):
        raise TypeError("resolver must be a BackendResolver")
    offered = tuple(candidates)
    for _ in range(2):
        try:
            chosen = await resolver.resolve(ResolutionRequest(policy, offered))
        except SandboxCapabilityError:
            continue
        if not any(chosen is candidate.backend for candidate in offered):
            raise ConformanceError("the resolver returned a backend it was not offered")
    try:
        await resolver.resolve(ResolutionRequest(policy, ()))
    except SandboxCapabilityError:
        return
    raise ConformanceError("the resolver accepted an empty candidate list")


async def _chunks(parts: Iterable[bytes]) -> AsyncIterator[OutputChunk]:
    for part in parts:
        yield OutputChunk("stdout", part)


async def check_redactor(redactor: Redactor, samples: Iterable[bytes]) -> None:
    """Verify a ``Redactor`` against ``samples`` that contain values it must replace.

    For each sample the check requires every reported span to lie inside the data
    and be at most ``max_match`` bytes long, at least one span to be reported, and
    ``redact_output`` to produce the same bytes as ``redact`` for the whole sample
    when the sample is split into two chunks at every position.

    Args:
        redactor: The implementation under test.
        samples: Non-empty byte strings, each containing at least one match.

    Raises:
        TypeError: If ``redactor`` is not a ``Redactor`` or a sample is not bytes.
        ValueError: If no samples are given.
        ConformanceError: If a span, ``max_match`` or the streamed output is wrong.
    """
    if not isinstance(redactor, Redactor):
        raise TypeError("redactor must be a Redactor")
    samples = tuple(samples)
    if not samples:
        raise ValueError("at least one sample is required")
    limit = redactor.max_match
    if type(limit) is not int or limit < 1:
        raise ConformanceError("max_match must be a positive integer")
    for sample in samples:
        if not isinstance(sample, bytes) or not sample:
            raise TypeError("samples must be non-empty bytes")
        spans = list(redactor.spans(RedactionRequest(sample, truncated=False)))
        if not spans:
            raise ConformanceError("redactor reported no span for a sample")
        for start, end in spans:
            if not 0 <= start < end <= len(sample) or end - start > limit:
                raise ConformanceError("redactor reported an invalid or overlong span")
        expected = redactor.redact(RedactionRequest(sample))
        for split in range(len(sample) + 1):
            parts = (sample[:split], sample[split:])
            streamed = b"".join(
                [chunk.data async for chunk in redactor.redact_output(_chunks(parts))]
            )
            if streamed != expected:
                raise ConformanceError("streamed redaction differs from whole-buffer redaction")


async def _expect_refusal(operation: Awaitable[object], message: str) -> None:
    try:
        await operation
    except SandboxArtifactError:
        return
    raise ConformanceError(message)


async def check_artifact_store(
    store: ArtifactStore, workdir: Path, *, key_prefix: str = "isolattice-conformance"
) -> None:
    """Exercise ``store`` with one disposable artifact and verify its contract.

    The check publishes, re-publishes, fetches, bounds and deletes one small
    artifact under ``<key_prefix>/<random>``. It checks preservation of signature
    metadata and refusal to overwrite a fetch destination. The signature is test
    data, not a cryptographic verification. It removes the artifact afterwards.

    Args:
        store: The implementation under test.
        workdir: An existing, empty, writable local directory for archives.
        key_prefix: The key prefix for the disposable artifact.

    Raises:
        ConformanceError: If the store violates its contract.
    """
    if not isinstance(store, ArtifactStore):
        raise TypeError("store must be an ArtifactStore")
    key = f"{key_prefix}/{uuid.uuid4().hex}/archive.tar"
    payload = b"isolattice conformance payload\n" * 64
    archive = workdir / "source"
    archive.write_bytes(payload)
    manifest = ArtifactManifest(
        kind=ArtifactKind.WORKSPACE_SNAPSHOT,
        backend="conformance",
        format="tar",
        archive=key,
        sha256=hashlib.sha256(payload).hexdigest(),
        size=len(payload),
        created_at="2000-01-01T00:00:00+00:00",
        signature=ArtifactSignature("conformance-test", "test-key", b"test-signature"),
    )
    if await store.exists(key):
        raise ConformanceError("a fresh key was reported as existing")
    await store.publish(ArtifactPublication(key, archive, manifest))
    try:
        if not await store.exists(key):
            raise ConformanceError("a published key was reported as missing")
        await _expect_refusal(
            store.publish(ArtifactPublication(key, archive, manifest)),
            "publishing an existing key did not fail",
        )
        fetched = workdir / "fetched"
        stored = await store.fetch(ArtifactFetch(key, fetched, max_bytes=len(payload)))
        if stored != manifest:
            raise ConformanceError("the fetched manifest differs from the published one")
        if fetched.read_bytes() != payload:
            raise ConformanceError("the fetched archive differs from the published one")
        existing = workdir / "existing"
        sentinel = b"existing destination"
        existing.write_bytes(sentinel)
        await _expect_refusal(
            store.fetch(ArtifactFetch(key, existing, max_bytes=len(payload))),
            "fetching to an existing destination did not fail",
        )
        try:
            unchanged = existing.read_bytes() == sentinel
        except OSError as error:
            raise ConformanceError("an existing destination was modified") from error
        if not unchanged:
            raise ConformanceError("an existing destination was modified")
        await _expect_refusal(
            store.fetch(ArtifactFetch(key, workdir / "bounded", max_bytes=len(payload) - 1)),
            "fetching beyond max_bytes did not fail",
        )
        await _expect_refusal(
            store.fetch(
                ArtifactFetch(f"{key}.missing", workdir / "missing", max_bytes=len(payload))
            ),
            "fetching a missing key did not fail",
        )
    except BaseException as error:
        try:
            if not await store.delete(key):
                raise ConformanceError("deleting a published key reported no artifact")
        except BaseException as cleanup_error:
            raise_with_cleanup("artifact store check and cleanup failed", error, cleanup_error)
        raise
    deleted = await store.delete(key)
    if not deleted:
        raise ConformanceError("deleting a published key reported no artifact")
    if await store.exists(key):
        raise ConformanceError("a deleted key was reported as existing")
    if await store.delete(key):
        raise ConformanceError("deleting a missing key reported an artifact")
