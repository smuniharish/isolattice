# Artifact signing

The optional `isolattice[signing]` extra provides Ed25519 implementations. Isolattice
never generates or persists keys; the caller owns private-key storage and explicitly
configures trusted public keys.

The extra depends on `cryptography`, which publishes no Windows ARM64 wheel; there it
builds from source and needs Rust and an OpenSSL installation. CI tests Windows ARM64
without this extra, and its signing tests are skipped.

```python
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from isolattice import Sandbox, SandboxConfiguration
from isolattice.signing import (
    Ed25519ArtifactSigner,
    Ed25519ArtifactVerifier,
    Ed25519SignerConfiguration,
    Ed25519VerifierConfiguration,
)


def create_signed_sandbox(backend, store, private_key_bytes: bytes) -> Sandbox:
    private_key = Ed25519PrivateKey.from_private_bytes(private_key_bytes)
    signer = Ed25519ArtifactSigner(Ed25519SignerConfiguration("snapshot-key-2026", private_key))
    verifier = Ed25519ArtifactVerifier(
        Ed25519VerifierConfiguration(signer.key_id, signer.public_key_bytes)
    )
    return Sandbox(
        SandboxConfiguration(
            backend=backend,
            artifact_store=store,
            artifact_signer=signer,
            trusted_artifact_verifiers={verifier.key_id: verifier},
            require_signed_artifacts=True,
        )
    )
```

`require_signed_artifacts` defaults to `False`. When enabled, unsigned artifacts are
rejected on restore and publication requires a configured signer. Regardless of
that setting, a manifest that contains a signature is rejected unless a verifier
with the matching trusted key ID and algorithm validates it. Unsigned artifacts
remain readable under the default configuration.

Signatures cover canonical JSON of the manifest fields, including the archive key
and SHA-256 digest, but exclude the signature field itself. Restore still validates
the digest, artifact kind, backend, format and archive members before handing an
archive to a backend. Signatures do not encrypt artifacts, authorize workloads or
prove that a trusted key was allowed to sign a particular policy. Key rotation and
revocation are caller-owned: configure all still-trusted verifiers and remove a key
only when artifacts it signed should no longer be accepted.

Downstream key managers can subclass the core
[`ArtifactSigner`](storage.md) and [`ArtifactVerifier`](storage.md) ABCs. Their
methods are asynchronous so external signing services can be used without blocking
the event loop.

`Ed25519VerifierConfiguration` accepts a loaded `Ed25519PublicKey` or the 32 raw
public-key bytes, so no separate raw-bytes constructor exists.

::: isolattice.signing.Ed25519ArtifactSigner

::: isolattice.signing.Ed25519SignerConfiguration

::: isolattice.signing.Ed25519ArtifactVerifier

::: isolattice.signing.Ed25519VerifierConfiguration
