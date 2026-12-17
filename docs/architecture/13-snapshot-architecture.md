# 13. Snapshot architecture

## Kinds

| Kind | Created by | Restored by | Format | Backends |
| --- | --- | --- | --- | --- |
| Workspace snapshot | `SandboxInstance.snapshot(SnapshotRequest(key))` | `Sandbox.create(SandboxCreateRequest(workspace_snapshot=key))` | `tar` | Linux, Windows AppContainer, Podman |
| Container snapshot | `ExecutionHandle.snapshot_container(ContainerSnapshotRequest(key))` | `Sandbox.create(SandboxCreateRequest(container_snapshot=key))` | `rootfs-tar` | Podman |
| Execution checkpoint | `ExecutionHandle.checkpoint(CheckpointRequest(key))` | `SandboxInstance.restore(CheckpointRestoreRequest(key))` | `backend-checkpoint` | Rootful Podman; see [checkpoints](14-checkpoint-architecture.md) |

All kinds are implemented. A backend without the feature raises
`SandboxCapabilityError`; there is no emulation.

![Snapshot flow from export through validation and sealing to verified restore](../assets/diagrams/snapshot-flow.png)

## Workspace snapshots

Workspace snapshots are cold. They require `workspace=True`, an instance in the
`ready` state and no active executions; the instance lock keeps new executions out
while `export_workspace()` writes an uncompressed tar into private staging. Restoring
populates the empty workspace of a new instance through `import_workspace()` before
the instance is returned.

## Container snapshots

`snapshot_container()` captures the root filesystem of a running execution while
the container is paused, so the archive is consistent, and leaves the execution
running. A new instance created with `container_snapshot=key` runs every execution
from that root through `import_root()`.

## Artifacts

An `ArtifactManifest` records `kind`, `backend`, `format`, `archive`, `sha256`, `size`
and `created_at`, serialized as JSON of at most 64 KiB. The runtime seals the
manifest after export, publishes archive and manifest through the `ArtifactStore`,
and after every fetch verifies the key, kind, producing backend, format, size and
SHA-256 digest before any backend sees the archive.

The optional `signature` field signs canonical JSON of all manifest fields except
the signature itself, including the archive key and SHA-256 digest. `ArtifactSigner`
and `ArtifactVerifier` are injectable asynchronous ABCs. The optional `signing`
extra supplies Ed25519 implementations; callers own private-key storage, key IDs,
rotation and distribution of trusted public keys. When a manifest is signed, restore
always requires a matching explicitly configured verifier. Set
`require_signed_artifacts=True` to also reject unsigned manifests and require a
signer for publication. With the default configuration, unsigned artifacts
remain readable, but a signed artifact is never accepted without verification.

Signatures authenticate manifest contents, not the workload's safety or the
confidentiality of stored data. They do not prove that the signer was authorized
to create a particular workload or backend policy. Restores still validate artifact
kind, backend, format, archive size, digest and archive members.

Archive validation:

- At most 16 GiB and 1,000,000 tar members.
- Workspace archives reject absolute, traversing, backslash and drive-letter names,
  devices, FIFOs and other special files, and every member must pass
  `tarfile.data_filter`.
- Root filesystem archives require every hard link to name an earlier member.
- Keys are slash-separated segments of `[A-Za-z0-9._-]`, at most 512 characters,
  without leading `.` or `-`, trailing `.`, Windows device names or the
  `.manifest.json` suffix; see `validate_artifact_key()`.

## Stores

```text
class ArtifactStore(ExtensionPoint):  # contract_version = 4
    async publish(ArtifactPublication(key, archive, manifest)) -> None
    async fetch(ArtifactFetch(key, destination, max_bytes)) -> ArtifactManifest
    async exists(ArtifactExistenceRequest(key)) -> bool
    async delete(ArtifactDeletionRequest(key)) -> bool
    async list(ArtifactListRequest(prefix="")) -> tuple[str, ...]   # optional
```

- `publish` never overwrites: an existing key raises `SandboxArtifactError`. The
  manifest is written last, so a key exists only when complete.
- `LocalArtifactStore(LocalArtifactStoreConfiguration(root))` copies the source
  into an owned file, publishes through exclusive links and atomically claims a manifest before deletion. It rejects
  pre-existing paths that resolve outside the root. Store directories and their parents must
  not be writable by untrusted principals: path checks cannot prevent a concurrent
  hostile symlink swap. Cancellation waits up to `cleanup_timeout` for filesystem
  workers; an unfinished worker has an unknown outcome and remains owned while the
  event loop runs.
- `S3ArtifactStore` (extra `s3`) uses aiobotocore, bounded multipart transfers and
  per-generation archive objects. It requires endpoints to enforce conditional
  `If-None-Match: *` writes and ETag `If-Match` deletes; support must be verified
  for the configured server. Manifest writes use one SDK attempt, and conflicts
  are checked against the stored record before cleanup. A lost manifest response
  is an unknown publication,
  so the candidate is retained rather than risking removal of published data.
  Definite rollback and archive deletion survive repeated cancellation and are
  bounded by `cleanup_timeout`; an unfinished cleanup stays owned while the event
  loop runs. Credentials are kept out of `repr`.
- `isolattice.testing.check_artifact_store(ArtifactStoreCheck(store, workdir))` checks a custom store
  against the contract, including signed-manifest preservation and exclusive
  fetch destinations, and raises `ConformanceError`. Its sample signature tests
  storage fidelity, not cryptographic verification.

Staging uses private directories under `SandboxConfiguration(staging_directory=...)` or the system
temporary directory and is removed after each operation.

See the [snapshots guide](../guides/snapshots.md) and the [storage API](../api/storage.md).
