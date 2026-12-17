"""Ed25519 artifact key behavior; this is cryptographic contract evidence only."""

from __future__ import annotations

import asyncio

import pytest

from isolattice import ArtifactSignature, ArtifactSigningRequest, SignatureVerification

_signing = pytest.importorskip("isolattice.signing")
_ed25519 = pytest.importorskip("cryptography.hazmat.primitives.asymmetric.ed25519")
Ed25519PrivateKey = _ed25519.Ed25519PrivateKey
Ed25519ArtifactSigner = _signing.Ed25519ArtifactSigner
Ed25519ArtifactVerifier = _signing.Ed25519ArtifactVerifier
Ed25519SignerConfiguration = _signing.Ed25519SignerConfiguration
Ed25519VerifierConfiguration = _signing.Ed25519VerifierConfiguration


def test_ed25519_signer_and_explicit_public_key_verifier() -> None:
    async def check() -> None:
        signer = Ed25519ArtifactSigner(
            Ed25519SignerConfiguration("release-key-1", Ed25519PrivateKey.generate())
        )
        verifier = Ed25519ArtifactVerifier(
            Ed25519VerifierConfiguration(signer.key_id, signer.public_key_bytes)
        )
        signature = await signer.sign(ArtifactSigningRequest(b"canonical manifest"))
        with pytest.raises(TypeError, match="ArtifactSigningRequest"):
            await signer.sign(b"canonical manifest")  # pyrefly: ignore[bad-argument-type]
        artifact_signature = ArtifactSignature("Ed25519", signer.key_id, signature)
        assert artifact_signature.value == signature
        assert await verifier.verify(SignatureVerification(b"canonical manifest", signature))
        assert not await verifier.verify(SignatureVerification(b"changed manifest", signature))

    asyncio.run(check())


def test_ed25519_key_inputs_are_validated() -> None:
    with pytest.raises(ValueError, match="key_id"):
        Ed25519ArtifactSigner(Ed25519SignerConfiguration("", Ed25519PrivateKey.generate()))
    with pytest.raises(TypeError, match="private_key"):
        Ed25519ArtifactSigner(Ed25519SignerConfiguration("key-1", b"private-key"))  # pyrefly: ignore[bad-argument-type]
    with pytest.raises(ValueError, match="32 raw"):
        Ed25519ArtifactVerifier(Ed25519VerifierConfiguration("key-1", b"short"))
