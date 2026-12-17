---
category: 14
status: runnable
---

# 14 Customization

Plugging your own extension points into a sandbox. Each extension point is an abstract
base class; you subclass it and pass the instance in explicitly. Nothing is discovered
or imported automatically.

| Script | What it shows | Engine |
| --- | --- | --- |
| [`podman_custom_extensions.py`](https://github.com/smuniharish/isolattice/blob/main/examples/14-customization/podman_custom_extensions.py) | A SQLite `ArtifactStore` checked with `check_artifact_store`, a counting `CommandRunner` passed to `PodmanBackendConfiguration(runner=...)`, and a workspace snapshot round trip through the custom store | Rootless Podman |
| [`podman_remote_authenticator.py`](https://github.com/smuniharish/isolattice/blob/main/examples/14-customization/podman_remote_authenticator.py) | A `SignedTokenAuthenticator` accepting HMAC-signed expiring tokens, checked with `check_authenticator`, guarding a loopback `RemoteServer`; expired and forged tokens are refused | Rootless Podman |
| [`podman_policy_configuration.py`](https://github.com/smuniharish/isolattice/blob/main/examples/14-customization/podman_policy_configuration.py) | Named policies from a strict `TomlConfigurationProvider`, a `BaselinePolicyValidator` loaded with `load_trusted_plugin` refusing a weak policy, and `select_backend` skipping an unreachable Podman connection | Rootless Podman |

| Extension point | Module | Built-in implementations | Passed to |
| --- | --- | --- | --- |
| `ArtifactStore` | `isolattice.storage` | `LocalArtifactStore(LocalArtifactStoreConfiguration(root))`, `S3ArtifactStore(S3ArtifactStoreConfiguration(...))` (`isolattice[s3]` extra) | `SandboxConfiguration(artifact_store=...)` |
| `EventSink` | `isolattice.events` | `LoggingEventSink()` | `SandboxConfiguration(event_sink=...)`; see [15](../15-observability/README.md) |
| `CommandRunner` | `isolattice.commands` | `SubprocessRunner` | `PodmanBackend`, `DockerBackend`, `KubernetesBackend` (`runner=...`) |
| `Backend`, `BackendSession`, `Boundary` | `isolattice.backend` | The built-in backends | `SandboxConfiguration(backend=...)` |
| `TerminationDriver` | `isolattice.termination` | Used with `terminate_boundary()` | Custom backends |
| `Authenticator` | `isolattice.remote` (`isolattice[remote]` extra) | `TokenAuthenticator(TokenAuthenticatorConfiguration(tokens))` | `RemoteServerConfiguration(backend, authenticator, journal=...)` |
| `PolicyValidator` | `isolattice.configuration` | `BaselinePolicyValidator(BaselinePolicyConfiguration(...))` | `SandboxConfiguration(policy_validators=[...])` |
| `ConfigurationProvider` | `isolattice.configuration` | `MappingConfigurationProvider(MappingConfigurationProviderConfiguration(policies))`, `TomlConfigurationProvider(TomlConfigurationProviderConfiguration(path))` | Your application |
| `BackendResolver` | `isolattice.resolution` | `CapabilityResolver(CapabilityResolverConfiguration(prefer=...))` | `select_backend(BackendSelectionRequest(policy, backends, resolver=...))` |

Every extension point derives from `ExtensionPoint` and carries a `contract_version`;
pinning a different version fails when the class is defined.
`load_trusted_plugin(PluginLoadRequest("pkg.mod:Class", base=..., trusted={...}))` imports an
implementation only if its reference is on your explicit allowlist.

## Prerequisites

- Python 3.12+ and a synced checkout (`uv sync`).
- An explicit Podman connection (rootless by default; `--allow-rootful` for an
  explicitly chosen rootful engine) and an already-local image containing `/bin/sh`.
- `podman_remote_authenticator.py` also needs the `remote` extra (`uv sync --extra remote`).

## Run

```shell
uv run python examples/14-customization/podman_custom_extensions.py --connection podman-machine-default --image docker.io/library/alpine:3.22
uv run python examples/14-customization/podman_remote_authenticator.py --connection podman-machine-default --image docker.io/library/alpine:3.22
uv run python examples/14-customization/podman_policy_configuration.py --connection podman-machine-default --image docker.io/library/alpine:3.22
```

## Expected output

```text
Store conformance: passed
Snapshot stored in SQLite: True
Restored workspace reads: kept in SQLite
Snapshot deleted: True
Engine clients started through the custom runner: <count>
```

`podman_remote_authenticator.py`:

```text
Authenticator conformance: passed
Remote output: signed:hello
Termination: terminated
Expired token rejected: True
Forged token rejected: True
Open sessions: 0
Unreconciled sessions: 0
```

`podman_policy_configuration.py`:

```text
Provider conformance: passed
Policies: loose, untrusted
Untrusted plugin refused: True
Selected the reachable backend: True
Loose policy refused by the baseline: True
Output: baseline-checked
Termination: terminated
```

## Acceptance

- `SQLiteArtifactStore` passes `isolattice.testing.check_artifact_store`: atomic
  publish that never overwrites, bounded fetch, `exists` and `delete`, and a structured
  `SandboxArtifactError` for every failure.
- A file written to `/workspace` is snapshotted into the SQLite store and read back from
  a new instance created with `workspace_snapshot=key`.
- Every Podman client the backend starts goes through `CountingRunner`, which delegates
  to `SubprocessRunner`.
- `SignedTokenAuthenticator` passes `isolattice.testing.check_authenticator`: each
  valid token maps to exactly its owner, and expired, forged, random and altered tokens
  return `None`. The server runs a command for the valid token and refuses to create a
  session for the expired or forged one.
- `TomlConfigurationProvider` passes `check_configuration_provider`; the baseline
  refuses the loose policy before any container is created; the unreachable
  connection is reported ineligible and the reachable one is selected; `os:system`
  is refused because it is not on the trusted allowlist.
- [`tests/integration/test_podman_backend.py`](https://github.com/smuniharish/isolattice/blob/main/tests/integration/test_podman_backend.py)
  runs the script;
  [`test_extension_points.py`](https://github.com/smuniharish/isolattice/blob/main/tests/unit/test_extension_points.py)
  covers the extension contracts.

## Cleanup

Closing each instance removes its owned container and workspace volume. The snapshot
is deleted from the store, and the SQLite database lives in a temporary directory
removed when the script exits. The remote server closes every session it owns when
it stops, and the script reports that none are open or unreconciled.

## Security

- Containers share the host kernel; kernel or engine exploits are out of scope.
- Extensions run in the caller's process with its privileges; only use code you trust.
- Artifact stores never vouch for integrity: Isolattice re-verifies size and SHA-256
  after every fetch, and keys are checked with `validate_artifact_key`.
- A command runner sees engine arguments, which can contain environment values. The
  example counts executable names only; never log full arguments.
- An event sink that raises is logged and ignored, so it cannot stop termination or
  cleanup.
- An authenticator decides who owns each remote session. The server refuses an owner
  that is not a 1 to 128 character string, and an authenticator that raises fails the
  request without creating a session. Key custody, rotation and revocation remain the
  deployment's responsibility; the example's in-memory key and plain-HTTP loopback
  server are for demonstration only.

See [custom integrations](../../docs/guides/custom-integrations.md),
[custom backends](../../docs/guides/custom-backend.md) and the
[extension API](../../docs/api/extension.md).
