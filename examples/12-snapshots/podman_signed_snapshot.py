"""Sign a workspace snapshot and restore it with an explicitly trusted key."""

import argparse
import asyncio
import tempfile

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from isolattice import (
    Capability,
    ExecutionRequest,
    LocalArtifactStore,
    LocalArtifactStoreConfiguration,
    PodmanBackend,
    PodmanBackendConfiguration,
    Sandbox,
    SandboxConfiguration,
    SandboxCreateRequest,
    SandboxPolicy,
    SnapshotRequest,
)
from isolattice.signing import (
    Ed25519ArtifactSigner,
    Ed25519ArtifactVerifier,
    Ed25519SignerConfiguration,
    Ed25519VerifierConfiguration,
)


async def main(connection: str, image: str, allow_rootful: bool = False) -> None:
    backend = PodmanBackend(
        PodmanBackendConfiguration(connection=connection, image=image, allow_rootful=allow_rootful)
    )
    policy = SandboxPolicy(
        workspace=True,
        required_capabilities=(Capability.WORKSPACE, Capability.SNAPSHOTS),
    )
    signer = Ed25519ArtifactSigner(
        Ed25519SignerConfiguration("example-ephemeral-key", Ed25519PrivateKey.generate())
    )
    verifier = Ed25519ArtifactVerifier(
        Ed25519VerifierConfiguration(signer.key_id, signer.public_key_bytes)
    )
    with tempfile.TemporaryDirectory() as directory:
        store = LocalArtifactStore(LocalArtifactStoreConfiguration(directory))
        async with Sandbox(
            SandboxConfiguration(
                backend=backend,
                artifact_store=store,
                artifact_signer=signer,
                trusted_artifact_verifiers={verifier.key_id: verifier},
                require_signed_artifacts=True,
            )
        ) as sandbox:
            async with await sandbox.create(SandboxCreateRequest(policy=policy)) as source:
                await source.run(
                    ExecutionRequest(
                        argv=("/bin/sh", "-c", "printf signed-state > /workspace/state.txt")
                    )
                )
                manifest = await source.snapshot(SnapshotRequest("signed/workspace"))
                if manifest.signature is None:
                    raise RuntimeError("workspace snapshot was not signed")
                print("Signature algorithm:", manifest.signature.algorithm)
                print("Signature key ID:", manifest.signature.key_id)

            async with await sandbox.create(
                SandboxCreateRequest(policy=policy, workspace_snapshot="signed/workspace")
            ) as restored:
                result = await restored.run(
                    ExecutionRequest(argv=("/bin/cat", "/workspace/state.txt"))
                )
                if result.stdout != b"signed-state":
                    raise RuntimeError("the signed workspace snapshot did not restore")
                print("Restored data:", result.stdout.decode())
                print("Trusted signer verified: True")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--connection", required=True)
    parser.add_argument(
        "--image", required=True, help="Local image containing /bin/sh and /bin/cat"
    )
    parser.add_argument(
        "--allow-rootful", action="store_true", help="Explicit privileged-engine opt-in"
    )
    arguments = parser.parse_args()
    asyncio.run(main(arguments.connection, arguments.image, arguments.allow_rootful))
