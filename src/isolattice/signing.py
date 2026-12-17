"""Optional Ed25519 signing for snapshot and checkpoint manifests."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import override

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)

from .storage import ArtifactSigner, ArtifactSigningRequest, ArtifactVerifier, SignatureVerification

__all__ = [
    "Ed25519ArtifactSigner",
    "Ed25519ArtifactVerifier",
    "Ed25519SignerConfiguration",
    "Ed25519VerifierConfiguration",
]

_ALGORITHM = "Ed25519"


def _validate_key_id(key_id: str) -> None:
    if not isinstance(key_id, str):
        raise TypeError("key_id must be a string")
    if not key_id or len(key_id) > 256 or not key_id.isprintable() or key_id != key_id.strip():
        raise ValueError("key_id must contain 1 to 256 printable characters")


@dataclass(frozen=True, slots=True)
class Ed25519SignerConfiguration:
    """A caller-managed Ed25519 private key and its stable identifier.

    Attributes:
        key_id: Stable caller-assigned identifier used by trusted verifiers.
        private_key: Ed25519 private key managed by the caller; hidden from ``repr``.

    Raises:
        TypeError: If ``private_key`` is not an Ed25519 private key.
        ValueError: If ``key_id`` is invalid.
    """

    key_id: str
    private_key: Ed25519PrivateKey = field(repr=False)

    def __post_init__(self) -> None:
        _validate_key_id(self.key_id)
        if not isinstance(self.private_key, Ed25519PrivateKey):
            raise TypeError("private_key must be an Ed25519PrivateKey")


@dataclass(frozen=True, slots=True)
class Ed25519VerifierConfiguration:
    """A public key the caller explicitly trusts, with its stable identifier.

    Attributes:
        key_id: Stable caller-assigned identifier matching the manifest signature.
        public_key: Trusted Ed25519 public key, or exactly 32 bytes of raw
            Ed25519 public-key material, which is parsed on construction.

    Raises:
        TypeError: If ``public_key`` is neither an Ed25519 public key nor bytes.
        ValueError: If the key ID or raw public-key encoding is invalid.
    """

    key_id: str
    public_key: Ed25519PublicKey | bytes

    def __post_init__(self) -> None:
        _validate_key_id(self.key_id)
        if isinstance(self.public_key, bytes):
            try:
                parsed = Ed25519PublicKey.from_public_bytes(self.public_key)
            except ValueError as error:
                raise ValueError("public_key must contain 32 raw Ed25519 bytes") from error
            object.__setattr__(self, "public_key", parsed)
        elif not isinstance(self.public_key, Ed25519PublicKey):
            raise TypeError("public_key must be an Ed25519PublicKey or raw bytes")


class Ed25519ArtifactSigner(ArtifactSigner):
    """Sign manifests with a caller-provided Ed25519 private key.

    Isolattice does not generate, persist, rotate or distribute keys. Keep the
    private key in caller-controlled protected storage.
    """

    def __init__(self, configuration: Ed25519SignerConfiguration, /) -> None:
        """Create a signer from an existing private key.

        Raises:
            TypeError: If ``configuration`` is not an ``Ed25519SignerConfiguration``.
        """
        if not isinstance(configuration, Ed25519SignerConfiguration):
            raise TypeError("configuration must be an Ed25519SignerConfiguration")
        self._key_id = configuration.key_id
        self._private_key = configuration.private_key

    @property
    @override
    def algorithm(self) -> str:
        return _ALGORITHM

    @property
    @override
    def key_id(self) -> str:
        return self._key_id

    @property
    def public_key_bytes(self) -> bytes:
        """Return the raw public key for distribution to trusted verifiers."""
        return self._private_key.public_key().public_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PublicFormat.Raw,
        )

    @override
    async def sign(self, request: ArtifactSigningRequest, /) -> bytes:
        if not isinstance(request, ArtifactSigningRequest):
            raise TypeError("request must be an ArtifactSigningRequest")
        return self._private_key.sign(request.payload)


class Ed25519ArtifactVerifier(ArtifactVerifier):
    """Verify manifests with a caller-provided trusted Ed25519 public key."""

    def __init__(self, configuration: Ed25519VerifierConfiguration, /) -> None:
        """Create a verifier from a public key explicitly trusted by the caller.

        Raises:
            TypeError: If ``configuration`` is not an ``Ed25519VerifierConfiguration``.
        """
        if not isinstance(configuration, Ed25519VerifierConfiguration):
            raise TypeError("configuration must be an Ed25519VerifierConfiguration")
        public_key = configuration.public_key
        if not isinstance(public_key, Ed25519PublicKey):
            raise TypeError("public_key must be an Ed25519PublicKey")
        self._key_id = configuration.key_id
        self._public_key = public_key

    @property
    @override
    def algorithm(self) -> str:
        return _ALGORITHM

    @property
    @override
    def key_id(self) -> str:
        return self._key_id

    @override
    async def verify(self, request: SignatureVerification, /) -> bool:
        if not isinstance(request, SignatureVerification):
            raise TypeError("request must be a SignatureVerification")
        try:
            self._public_key.verify(request.signature, request.payload)
        except InvalidSignature:
            return False
        return True
