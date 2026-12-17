# Artifact storage

Snapshots and checkpoints are published to an `ArtifactStore`. Isolattice
computes every manifest itself and re-verifies size and SHA-256 after each
fetch, so a store keeps bytes but never vouches for integrity. Subclass
`ArtifactStore` to keep artifacts anywhere, then check it with
[`check_artifact_store`](testing.md).

The conformance check verifies that signed-manifest metadata survives storage,
fetches never overwrite an existing destination, and cleanup errors remain
visible. Its sample signature is not a cryptographic verification.

Optional manifest signing uses injectable `ArtifactSigner` and `ArtifactVerifier`
ABCs. See [artifact signing](signing.md) for key trust and restore configuration.

```python
from isolattice import (
    LocalArtifactStore,
    LocalArtifactStoreConfiguration,
    S3ArtifactStore,
    S3ArtifactStoreConfiguration,
    Sandbox,
    SandboxConfiguration,
)

local_store = LocalArtifactStore(LocalArtifactStoreConfiguration("artifacts"))
local = Sandbox(SandboxConfiguration(backend=backend, artifact_store=local_store))
remote_store = S3ArtifactStore(S3ArtifactStoreConfiguration(bucket="sandbox-artifacts"))
remote = Sandbox(SandboxConfiguration(backend=backend, artifact_store=remote_store))
```

`S3ArtifactStore` needs the `s3` extra, and Ed25519 implementations need
`signing`; see [installation](../getting-started/installation.md) for installing
extras. An S3 endpoint must enforce `If-None-Match: *`
on writes and ETag `If-Match` on deletes. Test
those conditions on the actual endpoint: a server that silently ignores
conditional headers is not supported. RustFS is covered by the live S3 suite;
other implementations need their own verification.

S3 archives use unique internal generations. The manifest is the publication
point, and conditional deletion protects a newer generation from a stale delete.
Manifest writes use one SDK attempt even if other S3 requests have retries
configured. After a conflict, the store checks the persisted record before
cleaning the candidate. The endpoint and any intermediaries must not replay
conditional manifest requests in ways that violate these semantics.
If a manifest write loses its response or is cancelled, publication is **unknown**:
it might have succeeded. The candidate archive is retained and the error identifies
it for reconciliation. Never remove a candidate referenced by a current manifest.
An uncertain manifest deletion similarly retains its archive and reports the
unknown outcome. Existing artifacts written without generation metadata remain
readable and deletable.

Definite publication conflicts and archive deletions wait up to `cleanup_timeout`
(30 seconds by default) for cleanup, including repeated cancellation. A timeout
is reported as an unknown cleanup outcome. The store owns and logs the late task
while its event loop is running; process termination still requires operator
reconciliation.

For `LocalArtifactStore`, grant write access to the store directories and their
parents only to trusted principals. Checks reject existing paths resolving outside
the root, but do not protect against a hostile concurrent symlink swap. Publication
stages files exclusively under short names independent of the artifact key. Final
paths still need to fit the operating system and filesystem limits.
Cancelled filesystem operations wait up to `cleanup_timeout` (30 seconds by default)
for their worker to finish. If it is still running, the outcome is unknown and
the store retains and logs the worker while the event loop runs. A completed
operation can have side effects even though cancellation is propagated.

`ArtifactStore` contract version 4 passes one request object to each operation:
`publish(ArtifactPublication)`, `fetch(ArtifactFetch)`,
`exists(ArtifactExistenceRequest)`, `delete(ArtifactDeletionRequest)` and the
optional `list(ArtifactListRequest)`. `ArtifactSigner.sign(ArtifactSigningRequest)`
and `ArtifactVerifier.verify(SignatureVerification)` follow contract version 3.
Each request validates the artifact key, path types and the non-negative
`max_bytes` bound when it is built, and each operation raises `TypeError` for any
other argument type.

::: isolattice.ArtifactStore

::: isolattice.ArtifactSigner

::: isolattice.ArtifactSigningRequest

::: isolattice.ArtifactVerifier

::: isolattice.ArtifactPublication

::: isolattice.ArtifactFetch

::: isolattice.SignatureVerification

::: isolattice.LocalArtifactStore

::: isolattice.LocalArtifactStoreConfiguration

::: isolattice.S3ArtifactStore

::: isolattice.S3ArtifactStoreConfiguration

::: isolattice.S3Credentials
