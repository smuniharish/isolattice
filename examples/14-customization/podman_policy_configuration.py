"""Load named policies from TOML, enforce an organisation baseline and pick a backend.

A ``TomlConfigurationProvider`` reads named ``SandboxPolicy`` values from a file and
refuses the whole file on any unknown key or invalid value. A baseline
``PolicyValidator`` is loaded with ``load_trusted_plugin``, which imports only
references on an explicit allowlist. ``SandboxConfiguration(policy_validators=...)`` runs it
before any backend work, so a policy weaker than the baseline is refused up front.
``select_backend`` probes the candidate backends concurrently and returns the first
one whose report satisfies the policy. The chosen backend still validates and
enforces the policy itself when an instance is created.
"""

from __future__ import annotations

import argparse
import asyncio
import tempfile
from pathlib import Path

from isolattice import (
    BackendSelectionRequest,
    BaselinePolicyConfiguration,
    BaselinePolicyValidator,
    Capability,
    ExecutionRequest,
    PluginLoadRequest,
    PodmanBackend,
    PodmanBackendConfiguration,
    PolicyLookupRequest,
    PolicyValidator,
    Sandbox,
    SandboxCapabilityError,
    SandboxConfiguration,
    SandboxCreateRequest,
    ShellExecutionRequest,
    TomlConfigurationProvider,
    TomlConfigurationProviderConfiguration,
    load_trusted_plugin,
    select_backend,
)
from isolattice.testing import (
    ConfigurationProviderCheck,
    check_configuration_provider,
)

POLICIES = """
[policies.untrusted]
network = "none"
read_only_root = true
memory_bytes = 268435456
required_capabilities = ["memory_limit"]
execution_timeout = 60

[policies.loose]
network = "enabled"
read_only_root = false
execution_timeout = 600
"""

TRUSTED_PLUGINS = frozenset({"isolattice.configuration:BaselinePolicyValidator"})


async def main(connection: str, image: str) -> None:
    """Load policies, refuse a weak one and run the strict one on the selected backend."""
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "policies.toml"
        path.write_text(POLICIES, encoding="utf-8")
        provider = TomlConfigurationProvider(TomlConfigurationProviderConfiguration(path))
        await check_configuration_provider(ConfigurationProviderCheck(provider))
        print("Provider conformance: passed")
        print(f"Policies: {', '.join(await provider.names())}")
        untrusted = await provider.policy(PolicyLookupRequest("untrusted"))
        loose = await provider.policy(PolicyLookupRequest("loose"))

    try:
        load_trusted_plugin(
            PluginLoadRequest("os:system", base=PolicyValidator, trusted=TRUSTED_PLUGINS)
        )
    except PermissionError:
        print("Untrusted plugin refused: True")
    baseline_type = load_trusted_plugin(
        PluginLoadRequest(
            "isolattice.configuration:BaselinePolicyValidator",
            base=BaselinePolicyValidator,
            trusted=TRUSTED_PLUGINS,
        )
    )
    baseline = baseline_type(
        BaselinePolicyConfiguration(
            required_capabilities=(Capability.MEMORY_LIMIT,),
            max_execution_timeout=120,
            require_read_only_root=True,
        )
    )

    missing = PodmanBackend(
        PodmanBackendConfiguration(connection="isolattice-example-missing-connection", image=image)
    )
    real = PodmanBackend(PodmanBackendConfiguration(connection=connection, image=image))
    backend = await select_backend(BackendSelectionRequest(untrusted, [missing, real]))
    print(f"Selected the reachable backend: {backend is real}")

    async with Sandbox(
        SandboxConfiguration(backend=backend, policy_validators=[baseline])
    ) as sandbox:
        try:
            await sandbox.create(SandboxCreateRequest(policy=loose))
        except SandboxCapabilityError as error:
            print(f"Loose policy refused by the baseline: {'read-only' in str(error)}")
        async with await sandbox.create(SandboxCreateRequest(policy=untrusted)) as instance:
            result = await instance.run(
                ExecutionRequest.shell(
                    ShellExecutionRequest("echo baseline-checked", interpreter="/bin/sh")
                )
            )
        print(f"Output: {result.stdout.decode().strip()}")
        print(f"Termination: {result.termination.state}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--connection", required=True, help="rootless Podman connection name")
    parser.add_argument("--image", required=True, help="local image containing /bin/sh")
    arguments = parser.parse_args()
    asyncio.run(main(arguments.connection, arguments.image))
