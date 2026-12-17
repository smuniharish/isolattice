# Snapshots

Snapshots save files so a later instance can start from them. Isolattice has two
kinds, both published to an [artifact store](#choose-an-artifact-store) with a SHA-256
manifest:

| Kind | Captures | Create | Restore into | Backends |
| --- | --- | --- | --- | --- |
| Workspace snapshot | The instance workspace | `SandboxInstance.snapshot(SnapshotRequest(key))` | `Sandbox.create(SandboxCreateRequest(workspace_snapshot=key))` | Linux namespaces, macOS Seatbelt, Windows AppContainer, Podman, Docker Engine |
| Container snapshot | The root filesystem of a running execution | `ExecutionHandle.snapshot_container(ContainerSnapshotRequest(key))` | `Sandbox.create(SandboxCreateRequest(container_snapshot=key))` | Podman, Docker Engine |

Running processes are not saved; that is what [checkpoints](checkpoints.md) do. The
Windows Job Object and Kubernetes backends, and Podman's Docker-compatible API,
support neither kind.

!!! warning "Protect snapshot data"
    Snapshotting backends share the host kernel, so kernel and engine exploits are
    out of scope. A snapshot holds whatever the workload wrote, so protect it like
    the workload's data.

## Choose an artifact store

Snapshots need `SandboxConfiguration(artifact_store=...)`; without one, `snapshot()` and
`create()` with `SandboxCreateRequest(workspace_snapshot=...)` raise `SandboxCapabilityError`.

```python
from isolattice import (
    LocalArtifactStore,
    LocalArtifactStoreConfiguration,
    PodmanBackend,
    PodmanBackendConfiguration,
    Sandbox,
    SandboxConfiguration,
)

store = LocalArtifactStore(LocalArtifactStoreConfiguration("/srv/isolattice/artifacts"))
backend = PodmanBackend(
    PodmanBackendConfiguration(connection="podman-machine-default", image="localhost/tools:latest")
)
sandbox = Sandbox(SandboxConfiguration(backend=backend, artifact_store=store))
```

| Store | Use |
| --- | --- |
| `LocalArtifactStore(LocalArtifactStoreConfiguration(root))` | A trusted directory; copies each source archive into an owned file |
| `S3ArtifactStore(S3ArtifactStoreConfiguration(bucket=...))` | A bucket on an endpoint enforcing conditional writes and deletes; install `isolattice[s3]` |
| Your own `ArtifactStore` | See [custom integrations](custom-integrations.md#custom-artifact-store) |

Archives are staged in `SandboxConfiguration(staging_directory=...)`, which defaults to the system
temporary directory. The local store copies them into its own storage; provide
enough space for both staging and the stored archive.

Artifact keys are up to 512 characters of `/`-separated segments using
`A-Z a-z 0-9 . _ -`. Validate one up front with `validate_artifact_key(key)`. A store
never overwrites a key, so publishing an existing key raises `SandboxArtifactError`.
Keys appear in events; do not put secrets in them.

## Authenticate artifacts

SHA-256 detects corruption but does not establish who created an artifact. Install
`isolattice[signing]` and inject a caller-owned Ed25519 signer plus explicit trusted
public-key verifier when authentic artifacts are required:

```python
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from isolattice import Sandbox, SandboxConfiguration
from isolattice.signing import (
    Ed25519ArtifactSigner,
    Ed25519ArtifactVerifier,
    Ed25519SignerConfiguration,
    Ed25519VerifierConfiguration,
)


def signed_sandbox(backend, store, private_key_bytes: bytes) -> Sandbox:
    private_key = Ed25519PrivateKey.from_private_bytes(private_key_bytes)
    signer = Ed25519ArtifactSigner(Ed25519SignerConfiguration("snapshot-key-1", private_key))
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

Isolattice never creates or persists keys. Present signatures are always verified;
`require_signed_artifacts=True` also rejects unsigned artifacts and requires a signer
for publication. Signatures do not encrypt artifacts or establish that a signer was
authorized to create a workload. See the [signing API](../api/signing.md) for key
custody, rotation and custom verifier contracts.

## Workspace snapshots

A workspace snapshot is **cold**: no execution may be active, and new executions wait
until it finishes.

```python
from isolattice import ExecutionRequest, Sandbox, SandboxCreateRequest, SandboxPolicy

policy = SandboxPolicy(workspace=True)


async def save_and_restore(sandbox: Sandbox) -> bytes:
    async with await sandbox.create(SandboxCreateRequest(policy=policy)) as instance:
        path = instance.workspace_path
        await instance.run(ExecutionRequest(argv=("/bin/sh", "-c", f"echo ready > {path}/state")))
        manifest = await instance.snapshot(SnapshotRequest("projects/demo/workspace-1"))
        print(manifest.sha256, manifest.size)

    async with await sandbox.create(
        SandboxCreateRequest(policy=policy, workspace_snapshot="projects/demo/workspace-1"),
    ) as restored:
        result = await restored.run(ExecutionRequest(argv=("/bin/cat", f"{path}/state")))
        return result.stdout
```

Rules:

- The policy must set `workspace=True`, both when snapshotting and when restoring.
- The snapshot is an uncompressed tar. Before import, Isolattice re-verifies size and
  SHA-256 and rejects unsafe members (absolute paths, `..`, links escaping the root,
  devices) and archives over 1,000,000 members or 16 GiB.
- Restoring a workspace snapshot from another backend fails: the manifest records the
  backend name.

## Container snapshots (Podman and Docker)

A container snapshot pauses a **running** execution, exports its root filesystem with
`podman export` or `docker export`, and always resumes it. A new instance created from it runs every
execution from an owned image built from the archive; the image is removed when the
instance closes.

```python
import asyncio

from isolattice import ExecutionRequest, Sandbox, SandboxCreateRequest, SandboxPolicy

policy = SandboxPolicy(read_only_root=False)


async def capture_root(sandbox: Sandbox) -> None:
    async with await sandbox.create(SandboxCreateRequest(policy=policy)) as instance:
        handle = await instance.start(
            ExecutionRequest(argv=("/bin/sh", "-c", "echo tuned > /etc/tool.conf; sleep 60"))
        )
        await asyncio.sleep(1)
        await handle.snapshot_container(ContainerSnapshotRequest("images/tuned-root"))
        await handle.cancel(CancellationRequest())

    async with await sandbox.create(
        SandboxCreateRequest(policy=policy, container_snapshot="images/tuned-root"),
    ) as derived:
        result = await derived.run(ExecutionRequest(argv=("/bin/cat", "/etc/tool.conf")))
        print(result.stdout)
```

Rules:

- The execution must be running; otherwise `snapshot_container()` raises
  `SandboxStateError`.
- Only the container layer is captured. The `/workspace` volume and the `/tmp` tmpfs
  are not included.
- `read_only_root=False` is what makes root changes possible, so it is the useful
  setting here. That writable layer has no disk quota.
- You can combine both kinds:
  setting both `container_snapshot` and `workspace_snapshot` in `SandboxCreateRequest` imports the root first,
  then the workspace.

## Manage artifacts

The store API manages artifacts outside a sandbox:

```python
from isolattice import LocalArtifactStore


async def prune(store: LocalArtifactStore, key: str) -> None:
    if await store.exists(key):
        await store.delete(key)
```

Each publish and restore emits an `artifact.published` or `artifact.restored`
[event](../reference/events.md) with the key, kind and size.

## Examples and design

- [Workspace snapshot example](https://github.com/smuniharish/isolattice/blob/main/examples/12-snapshots/podman_workspace_snapshot.py)
- [Signed snapshot example](https://github.com/smuniharish/isolattice/blob/main/examples/12-snapshots/podman_signed_snapshot.py)
- [Container snapshot example](https://github.com/smuniharish/isolattice/blob/main/examples/12-snapshots/podman_container_snapshot.py)
- [Docker workspace and container snapshot example](https://github.com/smuniharish/isolattice/blob/main/examples/12-snapshots/docker_snapshots.py)
- [Snapshot architecture](../architecture/13-snapshot-architecture.md)
- [Storage API](../api/storage.md)
