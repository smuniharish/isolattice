---
category: 12
status: runnable
---

# 12 Snapshots

Cold filesystem snapshots stored as sealed artifacts and restored into a new instance.

| Script | What it shows | Engine |
| --- | --- | --- |
| [`podman_workspace_snapshot.py`](https://github.com/smuniharish/isolattice/blob/main/examples/12-snapshots/podman_workspace_snapshot.py) | Persistent `/workspace` across executions, `instance.snapshot(key)`, `Sandbox.create(workspace_snapshot=key)` | Rootless Podman |
| [`podman_signed_snapshot.py`](https://github.com/smuniharish/isolattice/blob/main/examples/12-snapshots/podman_signed_snapshot.py) | Ed25519 signature and restore with an explicitly trusted public key | Rootless Podman |
| [`podman_container_snapshot.py`](https://github.com/smuniharish/isolattice/blob/main/examples/12-snapshots/podman_container_snapshot.py) | `handle.snapshot_container(key)` of a running workload's root filesystem, `Sandbox.create(container_snapshot=key)` | Rootless Podman |
| [`docker_snapshots.py`](https://github.com/smuniharish/isolattice/blob/main/examples/12-snapshots/docker_snapshots.py) | Persistent `/workspace`, a workspace snapshot and a running root snapshot, both restored into one new instance | Docker Engine |

Every script stores artifacts in a `LocalArtifactStore` under a temporary directory.
Workspace snapshots also work with `LinuxNamespaceBackend` and
`WindowsAppContainerBackend` (see [08](../08-native-backends/README.md)).

## Prerequisites

- Python 3.12+ and a synced checkout (`uv sync`).
- Install the optional `signing` extra to run `podman_signed_snapshot.py`.
- An explicit Podman connection (rootless by default; `--allow-rootful` for an
  explicitly chosen rootful engine) and an already-local image containing `/bin/sh`.
- For `docker_snapshots.py`: the `docker` CLI, an explicit Docker Engine endpoint
  (not Podman's Docker-compatible API) and an already-local image containing
  `/bin/sh`. Pass `--allow-rootful` only for an engine you chose to run rootful.

## Run

```shell
uv run python examples/12-snapshots/podman_workspace_snapshot.py --connection podman-machine-default --image docker.io/library/alpine:3.22
uv run --extra signing python examples/12-snapshots/podman_signed_snapshot.py --connection podman-machine-default --image docker.io/library/alpine:3.22
uv run python examples/12-snapshots/podman_container_snapshot.py --connection podman-machine-default --image docker.io/library/alpine:3.22
uv run python examples/12-snapshots/docker_snapshots.py --host unix:///var/run/docker.sock --image docker.io/library/alpine:3.22 --allow-rootful
```

## Expected output

`podman_workspace_snapshot.py`:

```text
Second execution reads: state from run 1
Snapshot sha256: <first 16 hex digits>...
New instance reads: state from run 1
Owned volumes removed: True
```

`podman_signed_snapshot.py`:

```text
Signature algorithm: Ed25519
Signature key ID: example-ephemeral-key
Restored data: signed-state
Trusted signer verified: True
```

`podman_container_snapshot.py`:

```text
Snapshot of the running workload: <size> bytes
Snapshot sha256: <first 16 hex digits>...
New instance reads: model weights v1
Restored root is: read-only
Owned containers and imported image removed: True
```

`docker_snapshots.py`:

```text
Second execution reads: state from run 1
Workspace snapshot sha256: <first 16 hex digits>...
Root snapshot of the running workload: <first 16 hex digits>...
New instance reads: state from run 1 / model weights v1
Restored workspace is writable; restored root is: read-only
Owned containers, volumes and imported image removed: True
```

## Acceptance

- Workspace: with `workspace=True` and `WORKSPACE` and `SNAPSHOTS` required, a file
  written to `/workspace` in one execution must be readable in the next, and must be
  restored byte for byte into a new instance created from the snapshot key.
- Container: with `read_only_root=False` and `SNAPSHOTS` required, the workload writes
  `/var/tmp/app/state.txt` and prints `ready`; `snapshot_container()` pauses it,
  exports the root filesystem as a `rootfs-tar` artifact and resumes it. A new
  instance with the default read-only root must read the file and fail to write.
- Docker: the same workspace and container checks in one script. The restored
  instance must read both files, write to `/workspace` as UID 65534 and fail to
  write to its read-only root.
- Isolattice computes the `ArtifactManifest` (size and SHA-256) and re-verifies it
  after every fetch. Container snapshot imports reject devices and special files,
  unsafe names, dangling hard links and oversized archives.
- Signing is optional. Callers manage private keys and explicitly configure trusted
  public keys. The example creates an ephemeral key only to show the signature and
  verification flow; it is not suitable for persistent artifacts. Signatures
  authenticate manifest data but neither authorize the workload nor encrypt snapshot
  contents. See the [signing API](https://isolattice.readthedocs.io/en/latest/api/signing/).
- [`tests/integration/test_podman_backend.py`](https://github.com/smuniharish/isolattice/blob/main/tests/integration/test_podman_backend.py)
  runs the Podman scripts and
  [`test_docker_backend.py`](https://github.com/smuniharish/isolattice/blob/main/tests/integration/test_docker_backend.py)
  runs `docker_snapshots.py`;
  [`test_podman_container_snapshot.py`](https://github.com/smuniharish/isolattice/blob/main/tests/integration/test_podman_container_snapshot.py)
  covers more container snapshot cases.

## Cleanup

Closing an instance removes its owned workspace volume, containers and any Docker
transfer helper; closing the restored instance also removes the image imported from
the container snapshot. Each removal is verified, and closing fails if a resource
survives. The
temporary artifact directory is deleted when the script exits.

## Security

- Containers share the host kernel; kernel or engine exploits are out of scope.
- Snapshots are cold filesystem state, never process memory. Container snapshots
  exclude the workspace volume and the `/tmp` scratch.
- A SHA-256 manifest detects corruption; authenticity requires an explicitly
  configured trusted signature verifier. Keep artifact stores access-controlled.
- Workspace volumes and writable layers have no disk quota, so requiring `DISK_LIMIT`
  with either is rejected.
- Docker workspace imports are re-owned by UID 65534 with set-ID and sticky bits
  cleared. Podman's Docker-compatible API refuses Docker workspaces and snapshots.
- Do not snapshot secrets you would not store in the artifact store.

See [snapshots](https://isolattice.readthedocs.io/en/latest/guides/snapshots/) and the
[storage API](https://isolattice.readthedocs.io/en/latest/api/storage/).
