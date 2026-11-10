"""Optional Ed25519 signing for snapshot and checkpoint manifests."""

from __future__ import annotations

from typing import Self, override

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)

from .storage import ArtifactSigner, ArtifactVerifier

__all__ = ["Ed25519ArtifactSigner", "Ed25519ArtifactVerifier"]

_ALGORITHM = "Ed25519"


def _validate_key_id(key_id: str) -> None:
    if not isinstance(key_id, str):
        raise TypeError("key_id must be a string")
    if not key_id or len(key_id) > 256 or not key_id.isprintable() or key_id != key_id.strip():
        raise ValueError("key_id must contain 1 to 256 printable characters")


class Ed25519ArtifactSigner(ArtifactSigner):
    """Sign manifests with a caller-provided Ed25519 private key.

    Isolattice does not generate, persist, rotate or distribute keys. Keep the
    private key in caller-controlled protected storage.
    """

    def __init__(self, key_id: str, private_key: Ed25519PrivateKey) -> None:
        """Create a signer from an existing private key.

        Args:
            key_id: Stable caller-assigned identifier used by trusted verifiers.
            private_key: Ed25519 private key managed by the caller.

        Raises:
            TypeError: If ``private_key`` is not an Ed25519 private key.
            ValueError: If ``key_id`` is invalid.
        """
        _validate_key_id(key_id)
        if not isinstance(private_key, Ed25519PrivateKey):
            raise TypeError("private_key must be an Ed25519PrivateKey")
        self._key_id = key_id
        self._private_key = private_key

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
    async def sign(self, payload: bytes) -> bytes:
        if not isinstance(payload, bytes):
            raise TypeError("payload must be bytes")
        return self._private_key.sign(payload)


class Ed25519ArtifactVerifier(ArtifactVerifier):
    """Verify manifests with a caller-provided trusted Ed25519 public key."""

    def __init__(self, key_id: str, public_key: Ed25519PublicKey) -> None:
        """Create a verifier from a public key explicitly trusted by the caller.

        Args:
            key_id: Stable caller-assigned identifier matching the manifest signature.
            public_key: Trusted Ed25519 public key.

        Raises:
            TypeError: If ``public_key`` is not an Ed25519 public key.
            ValueError: If ``key_id`` is invalid.
        """
        _validate_key_id(key_id)
        if not isinstance(public_key, Ed25519PublicKey):
            raise TypeError("public_key must be an Ed25519PublicKey")
        self._key_id = key_id
        self._public_key = public_key

    @classmethod
    def from_public_bytes(cls, key_id: str, public_key: bytes) -> Self:
        """Create a verifier from a raw Ed25519 public key.

        Args:
            key_id: Stable caller-assigned identifier matching the manifest signature.
            public_key: Exactly 32 bytes of raw Ed25519 public-key material.

        Raises:
            TypeError: If ``public_key`` is not bytes.
            ValueError: If the key ID or public-key encoding is invalid.
        """
        _validate_key_id(key_id)
        if not isinstance(public_key, bytes):
            raise TypeError("public_key must be bytes")
        try:
            parsed = Ed25519PublicKey.from_public_bytes(public_key)
        except ValueError as error:
            raise ValueError("public_key must contain 32 raw Ed25519 bytes") from error
        return cls(key_id, parsed)

    @property
    @override
    def algorithm(self) -> str:
        return _ALGORITHM

    @property
    @override
    def key_id(self) -> str:
        return self._key_id

    @override
    async def verify(self, payload: bytes, signature: bytes) -> bool:
        if not isinstance(payload, bytes) or not isinstance(signature, bytes):
            raise TypeError("payload and signature must be bytes")
        try:
            self._public_key.verify(signature, payload)
        except InvalidSignature:
            return False
        return True
