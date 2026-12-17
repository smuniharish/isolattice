# Policy configuration and customization

Isolattice has no global plugin registry: every extension point is an abstract base
class passed explicitly as an instance. This page covers the extension points that
shape *which* policy is used and *where* it runs, plus versioning and trusted loading
of implementations.

| Extension point | Default implementation | Used by |
| --- | --- | --- |
| `PolicyValidator` | `BaselinePolicyValidator` | `SandboxConfiguration(policy_validators=[...])`, before any backend work |
| `ConfigurationProvider` | `MappingConfigurationProvider`, `TomlConfigurationProvider` | Your application, to look up named `SandboxPolicy` values |
| `BackendResolver` | `CapabilityResolver` | `select_backend(BackendSelectionRequest(policy, backends, resolver=...))` |
| `ResourceController` | `QuotaResourceController` | `SandboxConfiguration(resource_controller=..., tenant=...)`, before any backend work |

```python
import asyncio

from isolattice import (
    BackendSelectionRequest,
    BaselinePolicyConfiguration,
    BaselinePolicyValidator,
    Capability,
    ExecutionRequest,
    PodmanBackend,
    PodmanBackendConfiguration,
    Sandbox,
    SandboxConfiguration,
    SandboxCreateRequest,
    TomlConfigurationProvider,
    TomlConfigurationProviderConfiguration,
    select_backend,
)


async def main() -> None:
    policies = TomlConfigurationProvider(TomlConfigurationProviderConfiguration("policies.toml"))
    policy = await policies.policy(PolicyLookupRequest("untrusted"))
    backend = await select_backend(
        BackendSelectionRequest(
            policy,
            [
                PodmanBackend(
                    PodmanBackendConfiguration(
                        connection="primary", image="docker.io/library/alpine:3.22"
                    )
                ),
                PodmanBackend(
                    PodmanBackendConfiguration(
                        connection="fallback", image="docker.io/library/alpine:3.22"
                    )
                ),
            ],
        )
    )
    baseline = BaselinePolicyValidator(
        BaselinePolicyConfiguration(
            required_capabilities=(Capability.MEMORY_LIMIT,), require_read_only_root=True
        )
    )
    async with Sandbox(
        SandboxConfiguration(backend=backend, policy_validators=[baseline])
    ) as sandbox:
        async with await sandbox.create(SandboxCreateRequest(policy=policy)) as instance:
            result = await instance.run(ExecutionRequest(argv=("echo", "ok")))
            print(result.stdout)


asyncio.run(main())
```

A TOML file holds `[policies.<name>]` tables whose keys are `SandboxPolicy` fields;
nested `termination` and `instance_budget` tables and `egress_allowlist` arrays of
tables are supported, and enum values use their lower-case names:

```toml
[policies.untrusted]
network = "none"
read_only_root = true
memory_bytes = 268435456
required_capabilities = ["memory_limit"]
execution_timeout = 60

[policies.untrusted.termination]
graceful_timeout = 1
```

## Guarantees and limits

- **Validators only refuse.** They run in order and the first refusal raises
  `SandboxCapabilityError`; any other exception is wrapped in one, so a buggy
  validator fails closed. A validator cannot admit a policy the backend refuses:
  the backend's `prepare()` still validates and enforces every requested capability.
- **Configuration is strict.** Unknown keys, wrong types and invalid values refuse
  the *whole* file, so a typo never yields a silently weaker policy. Files are read
  off the event loop and bounded (1 MiB by default). Configuration validation is not
  enforcement.
- **Resolution is advisory.** `select_backend` discovers 1 to 64 distinct candidates
  concurrently; a probe that raises makes only that candidate ineligible. With no
  satisfying candidate it raises `SandboxCapabilityError` listing every reason. A
  resolver must return one of the offered backends. It never weakens the policy.
- **Contract versions.** Every extension point derives from `ExtensionPoint` and
  carries `contract_version` (default `CONTRACT_VERSION = 2`). Version 2 requires
  retry-safe backend session and resource-claim cleanup. Every later version
  makes each method take one validated request object and reject any other
  argument type. `BackendSession` publishes version 5; `Backend`,
  `ArtifactStore` and `Redactor` publish version 4; `ArtifactSigner`,
  `ArtifactVerifier`, `Authenticator`, `BackendResolver`, `CommandRunner`,
  `ConfigurationProvider`, `PlacementStrategy`, `RemoteAdmission` and
  `TerminationDriver` publish version 3. For backends, version 3 added durable
  recovery, and version 4 makes every backend operation take one typed request
  object (`PreparationRequest`, `BoundaryCreationRequest`,
  `BoundaryTerminationRequest` and so on) as its only positional argument;
  `BackendSession` version 5 extends this to the workspace, root-import and
  restore-environment operations. A recoverable
  backend journals original resource and boundary identities through
  `prepare_recoverable()` and reconciles restarted sessions only from that
  evidence with `reconcile_recoverable()`. Record a `<kind>-intent` resource before
  each allocation request and the `<kind>` resource with its identity once it
  returns. `RecoveryState.ready` only means preparation completed; with it false,
  reconcile when every intent is confirmed and refuse otherwise. An implementation may pin
  the version it was written for; a mismatch raises `TypeError` when the class is
  defined. Use a literal such as `contract_version = 4`: assigning the imported
  `CONTRACT_VERSION` follows future upgrades rather than pinning the written-for
  version. Unpinned implementations inherit the current version and must be audited
  for compatibility before use; a matching pin is not itself proof of conformance.
- **Trusted loading.** `load_trusted_plugin(PluginLoadRequest("package.module:Class",
  base=..., trusted={...}))` refuses any reference not on your explicit allowlist *before*
  importing it, then requires a concrete subclass of `base`. Importing runs the
  module's code with your process's privileges, so only list code you trust.

::: isolattice.ExtensionPoint

::: isolattice.CONTRACT_VERSION

::: isolattice.extension_points

::: isolattice.load_trusted_plugin

::: isolattice.PluginLoadRequest

::: isolattice.PolicyValidator

::: isolattice.BaselinePolicyValidator

::: isolattice.BaselinePolicyConfiguration

::: isolattice.ConfigurationProvider

::: isolattice.PolicyLookupRequest

::: isolattice.MappingConfigurationProvider

::: isolattice.MappingConfigurationProviderConfiguration

::: isolattice.TomlConfigurationProvider

::: isolattice.TomlConfigurationProviderConfiguration

::: isolattice.policy_from_mapping

::: isolattice.BackendResolver

::: isolattice.ResolutionRequest

::: isolattice.CapabilityResolver

::: isolattice.CapabilityResolverConfiguration

::: isolattice.Candidate

::: isolattice.select_backend

::: isolattice.BackendSelectionRequest

::: isolattice.policy_compatibility

::: isolattice.CompatibilityRequest

::: isolattice.PolicyRequirement

::: isolattice.EvidenceFreshness

## Quotas

A `ResourceController` passed as `SandboxConfiguration(resource_controller=..., tenant=...)`
admits every instance before its backend is prepared. `QuotaResourceController`
caps each tenant's concurrent instances and the memory, CPU and processes their
policies permit; a refused instance raises `SandboxQuotaError`. Claims are released
only after verified cleanup. Quotas count enforced limits, not measured use, and are
in-process: a fleet-wide quota needs a shared controller.

```python
from isolattice import (
    QuotaConfiguration,
    QuotaResourceController,
    Sandbox,
    SandboxConfiguration,
)

quotas = QuotaResourceController(QuotaConfiguration(max_instances=4, max_memory_bytes=2 * 1024**3))
sandbox = Sandbox(
    SandboxConfiguration(backend=backend, resource_controller=quotas, tenant="team-a")
)
```

::: isolattice.ResourceController

::: isolattice.QuotaResourceController

::: isolattice.QuotaConfiguration

::: isolattice.QuotaUsageRequest

::: isolattice.ResourceClaim

::: isolattice.ResourceClaimRequest
