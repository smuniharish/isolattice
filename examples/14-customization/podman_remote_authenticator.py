"""Serve rootless Podman sandboxes behind a custom expiring-token authenticator.

``SignedTokenAuthenticator`` subclasses ``isolattice.remote.Authenticator``. It
accepts HMAC-SHA256 signed ``owner.expiry.signature`` tokens, so the server needs
no token list and an issued token stops working once it expires. The server and
the client share this process only to keep the example self-contained; in
production the signing key comes from a secret store and the server runs behind
TLS.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import hashlib
import hmac
import secrets
import tempfile
import time
from pathlib import Path
from typing import override

from isolattice import (
    ExecutionRequest,
    PodmanBackend,
    PodmanBackendConfiguration,
    Sandbox,
    SandboxBackendError,
    SandboxConfiguration,
    SandboxCreateRequest,
    SandboxPolicy,
)
from isolattice.remote import (
    AuthenticationRequest,
    Authenticator,
    RemoteBackend,
    RemoteBackendConfiguration,
    RemoteEndpoint,
    RemoteServer,
    RemoteServerConfiguration,
)
from isolattice.testing import AuthenticatorCheck, check_authenticator


class SignedTokenAuthenticator(Authenticator):
    """Accepts HMAC-signed tokens that name their owner and expiry time."""

    def __init__(self, key: bytes) -> None:
        if len(key) < 32:
            raise ValueError("the signing key must be at least 32 bytes")
        self._key = key

    def issue(self, owner: str, lifetime: float) -> str:
        """Return a token for ``owner`` that expires ``lifetime`` seconds from now."""
        payload = f"{owner}.{int(time.time() + lifetime)}"
        return f"{payload}.{self._sign(payload)}"

    def _sign(self, payload: str) -> str:
        digest = hmac.new(self._key, payload.encode(), hashlib.sha256).digest()
        return base64.urlsafe_b64encode(digest).decode().rstrip("=")

    @override
    async def authenticate(self, request: AuthenticationRequest, /) -> str | None:
        token = request.token
        owner, _, rest = token.partition(".")
        expiry, _, signature = rest.partition(".")
        if not owner or not expiry.isdigit():
            return None
        if not hmac.compare_digest(signature, self._sign(f"{owner}.{expiry}")):
            return None
        return owner if int(expiry) > time.time() else None


async def rejected(url: str, token: str) -> bool:
    """Return whether the server refuses to create a session for ``token``."""
    try:
        async with (
            Sandbox(
                SandboxConfiguration(
                    backend=RemoteBackend(RemoteBackendConfiguration([RemoteEndpoint(url, token)]))
                )
            ) as sandbox,
            await sandbox.create(SandboxCreateRequest(policy=SandboxPolicy())),
        ):
            return False
    except SandboxBackendError:
        return True


async def main(connection: str, image: str) -> None:
    """Check the authenticator, run a command with a valid token and try bad ones."""
    authenticator = SignedTokenAuthenticator(secrets.token_bytes(32))
    valid = authenticator.issue("example", lifetime=300)
    expired = authenticator.issue("example", lifetime=-1)
    forged = SignedTokenAuthenticator(secrets.token_bytes(32)).issue("example", lifetime=300)
    await check_authenticator(
        AuthenticatorCheck(authenticator, {valid: "example"}, [expired, forged])
    )
    print("Authenticator conformance: passed")
    with tempfile.TemporaryDirectory() as directory:
        server = RemoteServer(
            RemoteServerConfiguration(
                PodmanBackend(PodmanBackendConfiguration(connection=connection, image=image)),
                authenticator,
                journal=Path(directory) / "remote-journal.sqlite3",
            )
        )
        async with server:
            backend = RemoteBackend(RemoteBackendConfiguration([RemoteEndpoint(server.url, valid)]))
            async with (
                Sandbox(SandboxConfiguration(backend=backend)) as sandbox,
                await sandbox.create(SandboxCreateRequest(policy=SandboxPolicy())) as instance,
            ):
                result = await instance.run(ExecutionRequest(argv=("/bin/echo", "signed:hello")))
            print(f"Remote output: {result.stdout.decode().strip()}")
            print(f"Termination: {result.termination.state}")
            print(f"Expired token rejected: {await rejected(server.url, expired)}")
            print(f"Forged token rejected: {await rejected(server.url, forged)}")
            print(f"Open sessions: {server.open_sessions}")
            print(f"Unreconciled sessions: {len(server.unreconciled)}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--connection", required=True, help="rootless Podman connection name")
    parser.add_argument("--image", required=True, help="local image containing /bin/echo")
    arguments = parser.parse_args()
    asyncio.run(main(arguments.connection, arguments.image))
