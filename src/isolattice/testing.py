"""Conformance checks for user-supplied extension implementations.

The checks are plain coroutines with no test-framework dependency, so they run
under pytest, unittest or a deployment health check.
"""

from __future__ import annotations

import hashlib
import os
import uuid
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, cast

from ._async import raise_with_cleanup
from .configuration import ConfigurationProvider, PolicyLookupRequest, PolicyValidator
from .errors import SandboxArtifactError, SandboxCapabilityError
from .models import (
    ArtifactDeletionRequest,
    ArtifactExistenceRequest,
    ArtifactKind,
    ArtifactManifest,
    ArtifactSignature,
    OutputChunk,
    SandboxPolicy,
)
from .observability import OutputRedactionRequest, RedactionRequest, Redactor
from .resolution import BackendResolver, Candidate, ResolutionRequest
from .storage import ArtifactFetch, ArtifactPublication, ArtifactStore

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Mapping

__all__ = [
    "ArtifactStoreCheck",
    "AuthenticatorCheck",
    "BackendResolverCheck",
    "ConfigurationProviderCheck",
    "ConformanceError",
    "PlacementStrategyCheck",
    "PolicyValidatorCheck",
    "RedactorCheck",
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


def _tuple(value: object, name: str) -> tuple[object, ...]:
    if isinstance(value, (str, bytes)) or not isinstance(value, Iterable):
        raise TypeError(f"{name} must be an iterable")
    return tuple(value)


@dataclass(frozen=True, slots=True)
class PlacementStrategyCheck:
    """Input of :func:`check_placement_strategy`.

    Attributes:
        strategy: The ``isolattice.remote.PlacementStrategy`` under test.
        rounds: How many times to order each candidate list; at least 1.
    """

    strategy: object
    rounds: int = 8

    def __post_init__(self) -> None:
        if type(self.rounds) is not int or self.rounds < 1:
            raise ValueError("rounds must be a positive integer")


@dataclass(frozen=True, slots=True)
class AuthenticatorCheck:
    """Input of :func:`check_authenticator`.

    Attributes:
        authenticator: The ``isolattice.remote.Authenticator`` under test.
        valid: Non-empty mapping of currently valid tokens to their expected owners;
            frozen into a read-only copy.
        invalid: Tokens that must be rejected, such as expired or revoked ones.
    """

    authenticator: object
    valid: Mapping[str, str] = field(repr=False)
    invalid: Iterable[str] = field(default=(), repr=False)

    def __post_init__(self) -> None:
        if not hasattr(self.valid, "items"):
            raise TypeError("valid must be a mapping of token to owner")
        valid = dict(self.valid.items())
        if not valid:
            raise ValueError("at least one valid token is required")
        for token, owner in valid.items():
            if not isinstance(token, str) or not isinstance(owner, str):
                raise TypeError("valid must map string tokens to string owners")
            if not token:
                raise ValueError("valid tokens must not be empty")
            if not 1 <= len(owner) <= 128:
                raise ValueError("expected owners must be strings of 1 to 128 characters")
        invalid = _tuple(self.invalid, "invalid")
        if not all(isinstance(token, str) for token in invalid):
            raise TypeError("invalid tokens must be strings")
        if not all(invalid):
            raise ValueError("invalid tokens must not be empty")
        object.__setattr__(self, "valid", MappingProxyType(valid))
        object.__setattr__(self, "invalid", invalid)


@dataclass(frozen=True, slots=True)
class PolicyValidatorCheck:
    """Input of :func:`check_policy_validator`.

    Attributes:
        validator: The ``PolicyValidator`` under test.
        admitted: Policies it must accept.
        refused: Policies it must refuse; at least one policy is required overall.
    """

    validator: object
    admitted: Iterable[SandboxPolicy] = ()
    refused: Iterable[SandboxPolicy] = ()

    def __post_init__(self) -> None:
        admitted = _tuple(self.admitted, "admitted")
        refused = _tuple(self.refused, "refused")
        if not all(isinstance(policy, SandboxPolicy) for policy in (*admitted, *refused)):
            raise TypeError("admitted and refused must contain SandboxPolicy values")
        if not admitted and not refused:
            raise ValueError("at least one admitted or refused policy is required")
        object.__setattr__(self, "admitted", admitted)
        object.__setattr__(self, "refused", refused)


@dataclass(frozen=True, slots=True)
class BackendResolverCheck:
    """Input of :func:`check_backend_resolver`.

    Attributes:
        resolver: The ``BackendResolver`` under test.
        policy: The policy passed to every resolution.
        candidates: The candidates offered to the resolver.
    """

    resolver: object
    policy: SandboxPolicy
    candidates: Iterable[Candidate]

    def __post_init__(self) -> None:
        if not isinstance(self.policy, SandboxPolicy):
            raise TypeError("policy must be a SandboxPolicy")
        candidates = _tuple(self.candidates, "candidates")
        if not all(isinstance(candidate, Candidate) for candidate in candidates):
            raise TypeError("candidates must be Candidate values")
        object.__setattr__(self, "candidates", candidates)


@dataclass(frozen=True, slots=True)
class RedactorCheck:
    """Input of :func:`check_redactor`.

    Attributes:
        redactor: The implementation under test.
        samples: Non-empty byte strings, each containing at least one match.
    """

    redactor: object
    samples: Iterable[bytes] = field(repr=False)

    def __post_init__(self) -> None:
        samples = _tuple(self.samples, "samples")
        if not samples:
            raise ValueError("at least one sample is required")
        if not all(isinstance(sample, bytes) and sample for sample in samples):
            raise TypeError("samples must be non-empty bytes")
        object.__setattr__(self, "samples", samples)


@dataclass(frozen=True, slots=True)
class ArtifactStoreCheck:
    """Input of :func:`check_artifact_store`.

    Attributes:
        store: The implementation under test.
        workdir: An existing, empty, writable local directory for archives.
        key_prefix: The key prefix for the disposable artifact.
    """

    store: object
    workdir: Path
    key_prefix: str = "isolattice-conformance"

    def __post_init__(self) -> None:
        if not isinstance(self.workdir, (str, os.PathLike)):
            raise TypeError("workdir must be a path")
        if not isinstance(self.key_prefix, str) or not self.key_prefix:
            raise TypeError("key_prefix must be a non-empty string")
        object.__setattr__(self, "workdir", Path(self.workdir))


@dataclass(frozen=True, slots=True)
class ConfigurationProviderCheck:
    """Input of :func:`check_configuration_provider`.

    Attributes:
        provider: The implementation under test.

    Raises:
        TypeError: If ``provider`` is not a ``ConfigurationProvider``.
    """

    provider: ConfigurationProvider

    def __post_init__(self) -> None:
        if not isinstance(self.provider, ConfigurationProvider):
            raise TypeError("provider must be a ConfigurationProvider")


def check_placement_strategy(check: PlacementStrategyCheck, /) -> None:
    """Verify that a remote ``PlacementStrategy`` returns permutations of its input.

    The check calls ``strategy.order`` ``rounds`` times on synthetic loopback
    candidates with different loads and latencies, including an empty and a
    single-candidate list, and requires each result to contain exactly the
    candidates it was given. It needs the ``isolattice[remote]`` extra.

    Args:
        check: The strategy under test and the number of rounds.

    Raises:
        TypeError: If ``check`` is not a :class:`PlacementStrategyCheck` or its
            strategy is not a ``PlacementStrategy``.
        ConformanceError: If an order is not a permutation of its candidates.
    """
    from .remote import EndpointStatus, PlacementRequest, PlacementStrategy, RemoteEndpoint

    if not isinstance(check, PlacementStrategyCheck):
        raise TypeError("check must be a PlacementStrategyCheck")
    strategy, rounds = check.strategy, check.rounds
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
            ordered = list(strategy.order(PlacementRequest(candidates)))
            if sorted(map(id, ordered)) != sorted(map(id, candidates)):
                raise ConformanceError("order did not return a permutation of its candidates")


async def check_authenticator(check: AuthenticatorCheck, /) -> None:
    """Verify that a remote ``Authenticator`` maps tokens to their owners.

    Every token in ``valid`` must authenticate, repeatedly, as exactly its owner,
    which must be a string of 1 to 128 characters. Every token in ``invalid``, plus
    a random token and each valid token with its last character changed, must
    return ``None``. It needs the ``isolattice[remote]`` extra.

    Args:
        check: The authenticator under test and its valid and invalid tokens.

    Raises:
        TypeError: If ``check`` is not an :class:`AuthenticatorCheck` or its
            authenticator is not an ``Authenticator``.
        ConformanceError: If a token maps to the wrong owner or is not rejected.
    """
    from .remote import AuthenticationRequest, Authenticator

    if not isinstance(check, AuthenticatorCheck):
        raise TypeError("check must be an AuthenticatorCheck")
    authenticator, valid = check.authenticator, check.valid
    if not isinstance(authenticator, Authenticator):
        raise TypeError("authenticator must be an Authenticator")
    rejected = [*check.invalid, uuid.uuid4().hex * 2]
    for token, owner in valid.items():
        for _ in range(2):
            if await authenticator.authenticate(AuthenticationRequest(token)) != owner:
                raise ConformanceError("a valid token did not authenticate as its owner")
        changed = token[:-1] + ("A" if token[-1:] != "A" else "B")
        if changed not in valid:
            rejected.append(changed)
    for token in rejected:
        if await authenticator.authenticate(AuthenticationRequest(token)) is not None:
            raise ConformanceError("an invalid token was authenticated")


def check_policy_validator(check: PolicyValidatorCheck, /) -> None:
    """Verify that a ``PolicyValidator`` admits and refuses policies consistently.

    Each policy in ``admitted`` must pass twice, and each policy in ``refused`` must
    raise ``SandboxCapabilityError`` twice, so the decision is deterministic.

    Args:
        check: The validator under test and the policies it must admit or refuse.

    Raises:
        TypeError: If ``check`` is not a :class:`PolicyValidatorCheck` or its
            validator is not a ``PolicyValidator``.
        ConformanceError: If a decision differs from the expectation.
    """
    if not isinstance(check, PolicyValidatorCheck):
        raise TypeError("check must be a PolicyValidatorCheck")
    validator = check.validator
    if not isinstance(validator, PolicyValidator):
        raise TypeError("validator must be a PolicyValidator")
    accepted, rejected = check.admitted, check.refused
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


async def check_configuration_provider(check: ConfigurationProviderCheck, /) -> None:
    """Verify that a ``ConfigurationProvider`` serves exactly the policies it names.

    ``names()`` must return unique strings in a stable order, each name must
    resolve to a ``SandboxPolicy``, an undefined name must raise ``KeyError``, and
    a lookup that is not a ``PolicyLookupRequest`` must raise ``TypeError``.

    Args:
        check: The provider under test.

    Raises:
        TypeError: If ``check`` is not a :class:`ConfigurationProviderCheck`.
        ConformanceError: If the provider violates its contract.
    """
    if not isinstance(check, ConfigurationProviderCheck):
        raise TypeError("check must be a ConfigurationProviderCheck")
    provider = check.provider
    names = await provider.names()
    if not isinstance(names, tuple) or not all(isinstance(name, str) for name in names):
        raise ConformanceError("names() must return a tuple of strings")
    if len(set(names)) != len(names) or await provider.names() != names:
        raise ConformanceError("names() must be unique and stable")
    for name in names:
        if not isinstance(await provider.policy(PolicyLookupRequest(name)), SandboxPolicy):
            raise ConformanceError(f"policy {name!r} is not a SandboxPolicy")
    try:
        await provider.policy(cast("Any", names[0] if names else "undefined"))
    except TypeError:
        pass
    else:
        raise ConformanceError("a lookup that is not a PolicyLookupRequest did not raise TypeError")
    missing = PolicyLookupRequest(f"undefined-{uuid.uuid4().hex}")
    try:
        await provider.policy(missing)
    except KeyError:
        return
    raise ConformanceError("an undefined policy name did not raise KeyError")


async def check_backend_resolver(check: BackendResolverCheck, /) -> None:
    """Verify that a ``BackendResolver`` only chooses among its candidates.

    The resolver must, twice, return one of the candidates' backends (by
    identity) or raise ``SandboxCapabilityError``, and must refuse an empty
    candidate list.

    Args:
        check: The resolver under test, the policy and the offered candidates.

    Raises:
        TypeError: If ``check`` is not a :class:`BackendResolverCheck` or its
            resolver is not a ``BackendResolver``.
        ConformanceError: If the resolver chose an unknown backend or accepted no
            candidates.
    """
    if not isinstance(check, BackendResolverCheck):
        raise TypeError("check must be a BackendResolverCheck")
    resolver, policy, offered = check.resolver, check.policy, tuple(check.candidates)
    if not isinstance(resolver, BackendResolver):
        raise TypeError("resolver must be a BackendResolver")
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


async def check_redactor(check: RedactorCheck, /) -> None:
    """Verify a ``Redactor`` against samples that contain values it must replace.

    For each sample the check requires every reported span to lie inside the data
    and be at most ``max_match`` bytes long, at least one span to be reported, and
    ``redact_output`` to produce the same bytes as ``redact`` for the whole sample
    when the sample is split into two chunks at every position.

    Args:
        check: The redactor under test and its samples.

    Raises:
        TypeError: If ``check`` is not a :class:`RedactorCheck` or its redactor is
            not a ``Redactor``.
        ConformanceError: If a span, ``max_match`` or the streamed output is wrong.
    """
    if not isinstance(check, RedactorCheck):
        raise TypeError("check must be a RedactorCheck")
    redactor = check.redactor
    if not isinstance(redactor, Redactor):
        raise TypeError("redactor must be a Redactor")
    samples = tuple(check.samples)
    limit = redactor.max_match
    if type(limit) is not int or limit < 1:
        raise ConformanceError("max_match must be a positive integer")
    for sample in samples:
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
                [
                    chunk.data
                    async for chunk in redactor.redact_output(
                        OutputRedactionRequest(_chunks(parts))
                    )
                ]
            )
            if streamed != expected:
                raise ConformanceError("streamed redaction differs from whole-buffer redaction")


async def _expect_refusal(operation: Awaitable[object], message: str) -> None:
    try:
        await operation
    except SandboxArtifactError:
        return
    raise ConformanceError(message)


async def check_artifact_store(check: ArtifactStoreCheck, /) -> None:
    """Exercise a store with one disposable artifact and verify its contract.

    The check publishes, re-publishes, fetches, bounds and deletes one small
    artifact under ``<key_prefix>/<random>``. It checks preservation of signature
    metadata and refusal to overwrite a fetch destination. The signature is test
    data, not a cryptographic verification. It removes the artifact afterwards.

    Args:
        check: The store under test, a working directory and the key prefix.

    Raises:
        TypeError: If ``check`` is not an :class:`ArtifactStoreCheck` or its store
            is not an ``ArtifactStore``.
        ConformanceError: If the store violates its contract.
    """
    if not isinstance(check, ArtifactStoreCheck):
        raise TypeError("check must be an ArtifactStoreCheck")
    store, workdir, key_prefix = check.store, check.workdir, check.key_prefix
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
    exists = ArtifactExistenceRequest(key)
    deletion = ArtifactDeletionRequest(key)
    try:
        await store.exists(cast("Any", key))
    except TypeError:
        pass
    else:
        raise ConformanceError(
            "a lookup that is not an ArtifactExistenceRequest did not raise TypeError"
        )
    if await store.exists(exists):
        raise ConformanceError("a fresh key was reported as existing")
    await store.publish(ArtifactPublication(key, archive, manifest))
    try:
        if not await store.exists(exists):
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
            if not await store.delete(deletion):
                raise ConformanceError("deleting a published key reported no artifact")
        except BaseException as cleanup_error:
            raise_with_cleanup("artifact store check and cleanup failed", error, cleanup_error)
        raise
    deleted = await store.delete(deletion)
    if not deleted:
        raise ConformanceError("deleting a published key reported no artifact")
    if await store.exists(exists):
        raise ConformanceError("a deleted key was reported as existing")
    if await store.delete(deletion):
        raise ConformanceError("deleting a missing key reported an artifact")
