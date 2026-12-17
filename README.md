<p align="center">
  <img src="https://raw.githubusercontent.com/smuniharish/isolattice/main/docs/assets/logo.svg" alt="Isolattice logo" width="96">
</p>

<h1 align="center">Isolattice</h1>

<p align="center">
  <img src="https://img.shields.io/badge/python-3.12%20%7C%203.13%20%7C%203.14%20%7C%203.15-blue.svg" alt="Python 3.12 | 3.13 | 3.14 | 3.15">
  <img src="https://img.shields.io/badge/status-production%2Fstable-brightgreen.svg" alt="Development status: production/stable">
  <img src="https://img.shields.io/badge/typing-typed-blue.svg" alt="Typed">
  <img src="https://img.shields.io/badge/dependencies-none-brightgreen.svg" alt="No runtime dependencies">
  <a href="https://github.com/smuniharish/isolattice/blob/main/LICENSE"><img src="https://img.shields.io/badge/license-Apache%202.0-blue.svg" alt="License: Apache 2.0"></a>
</p>

**Run sandboxed workloads from Python with explicit policies and verified cleanup.**

Choose a backend and tell Isolattice what your workload needs, such as a
read-only root or a memory limit. If the backend cannot enforce a required
capability, Isolattice refuses to create the sandbox. After a run, it checks
whether the execution boundary is empty and its resources have been released.
You use the same typed async API across native, container, Kubernetes and
remote backends, but the available guarantees depend on your setup.

<p align="center">
  <img src="https://raw.githubusercontent.com/smuniharish/isolattice/main/docs/assets/diagrams/architecture-overview.png" alt="Isolattice architecture" width="720">
</p>

> **Security scope:** Containers, Pods, Linux namespaces and AppContainers share
> the host or node kernel; kernel, engine, runtime and cluster exploits are
> outside the threat model. macOS Seatbelt also shares the host kernel and runs
> as the calling user. Windows Job Objects provide containment and resource
> control, not a security boundary. No backend is certified for hostile
> multi-tenant workloads, and an independent third-party security review has not
> been completed. See the [security guarantees](https://github.com/smuniharish/isolattice/blob/main/docs/security/guarantees.md)
> and [platform limitations](https://github.com/smuniharish/isolattice/blob/main/docs/security/platform-limitations.md).

## Why Isolattice

If you run external commands or generated code, you can use the same
execution and cleanup code without assuming every platform enforces the same
restrictions.

| Requirement | Approach |
| --- | --- |
| Backend-specific enforcement | Each backend reports capabilities as supported, limited or unsupported, with evidence for the configured host |
| Required policies | Requested guarantees and budgets are enforced or rejected with `SandboxCapabilityError` |
| Resource ownership | Execution boundaries are tracked by identity, with cleanup on completion, failure and cancellation |
| Termination verification | An unverified stop is reported as unknown rather than successful termination |
| Portable integration | One async API supports native, container, Kubernetes and remote backends |

Isolattice does not replace a container engine, orchestrator or virtual machine.
Applications must select a backend appropriate for their workload and threat
model.

## Highlights

- **Async lifecycle.** Create, run, stream, cancel, stop and close through async
  APIs. Pause and resume are available on supported Linux, Podman and Docker
  configurations. Async context managers own cleanup.
- **Fail-closed policies.** Network access, root writability, resource limits
  and timeouts are enforced or refused according to backend capabilities.
- **Kubernetes network policies.** Optional owned deny-all and CIDR/protocol/port
  allowlists, with an in-Pod enforcement probe before workload release. The CNI
  and cluster policy administration remain trusted.
- **Capability discovery.** `Sandbox.discover()` reports capability states and
  evidence for the configured backend.
- **Verified termination.** Graceful and forced termination, retries and a
  cleanup deadline; unfinished cleanup remains owned and is reported.
- **Bounded output.** Stream stdout and stderr with per-stream limits and
  truncation indicators.
- **Snapshots and checkpoints.** Workspace snapshots on Podman, Docker Engine and
  every native backend except Windows Job Objects, whole-container snapshots on
  Podman and Docker Engine, and CRIU checkpoints on rootful Podman. SHA-256
  manifests are verified on read; optional Ed25519 signatures authenticate
  manifests against caller-configured trusted keys.
- **Extensible through ABCs.** Bring your own `ArtifactStore`, `EventSink`,
  `CommandRunner` or `Backend`. A local store is built in and an S3 store is an
  optional extra. OpenTelemetry integrations provide lifecycle metrics and
  tracing.
- **Remote service.** Use authenticated, owner-scoped sessions with server-side
  leases and crash reconciliation.
- **Typed and lightweight.** The core has no runtime dependencies, ships type
  hints and supports Python 3.12 to 3.15.

## Backends

| Backend | Boundary | Live-tested on |
| --- | --- | --- |
| `PodmanBackend` | One restricted container per execution; rootless by default | CI on Ubuntu: rootless, rootful runc with CRIU, and a remote engine over `ssh://`. Locally: Podman machine on Windows 11 |
| `DockerBackend` | One restricted container per execution through the Docker Engine API | CI: Docker Engine on Ubuntu. Locally: Podman's Docker-compatible API |
| `KubernetesBackend` | One owned Pod per execution; optional owned NetworkPolicy and in-Pod enforcement probe | Single-node kind cluster, in CI and locally |
| `LinuxNamespaceBackend` | User, PID, mount, network, IPC and UTS namespaces, delegated cgroup v2, seccomp and Landlock | CI on Ubuntu 24.04 and WSL 2, each with a delegated systemd scope |
| `MacOSSeatbeltBackend` | One process under a deny-default Seatbelt profile; no network or process creation; runs as the calling user | CI on macOS 15 and 26, Apple silicon and Intel |
| `WindowsAppContainerBackend` | Less-privileged AppContainer inside nested Job Objects; no network | CI on Windows Server, and Windows 11 |
| `WindowsJobBackend` | Job Object containment and budgets. **Not a security boundary:** files, network and registry stay reachable | CI on Windows Server, and Windows 11 |

On macOS, workloads can use `MacOSSeatbeltBackend` or a container backend
connected to a Podman machine or remote engine. The core suite and Seatbelt
backend are tested on macOS 15 and 26, on Apple silicon and Intel.

Remote execution is available through a remote container engine or the optional
`isolattice[remote]` service. The service provides authenticated, owner-scoped
sessions, TLS beyond loopback, leases, idempotent session creation and
reconciliation of owned resources after a crash. It transfers checkpoints but
does not transfer snapshots or pause requests.

The [tested platforms](https://github.com/smuniharish/isolattice/blob/main/docs/reference/tested-platforms.md)
page describes the configurations and evidence for each CI job. The
[platform limitations](https://github.com/smuniharish/isolattice/blob/main/docs/security/platform-limitations.md)
page documents backend-specific restrictions.

## Installation

Install from PyPI:

```bash
python -m pip install isolattice              # core, no runtime dependencies
python -m pip install "isolattice[s3]"        # S3 artifact storage
python -m pip install "isolattice[otel]"      # OpenTelemetry metrics and tracing
python -m pip install "isolattice[fastapi]"   # FastAPI example dependencies
python -m pip install "isolattice[signing]"   # Ed25519 artifact signing
python -m pip install "isolattice[remote]"    # Remote service and client
```

Podman requires its client and an explicit connection; Docker requires its
client and an API endpoint; Kubernetes requires `kubectl` and a kubeconfig. The
Linux namespace backend also needs a delegated cgroup v2 subtree. See the
[installation guide](https://github.com/smuniharish/isolattice/blob/main/docs/getting-started/installation.md)
for platform prerequisites.

## Quickstart

This example uses the API released in [0.4.0](https://pypi.org/project/isolattice/0.4.0/).
If you are upgrading from 0.3.x, see
the [0.4 migration guide](https://github.com/smuniharish/isolattice/blob/main/docs/guides/migrating-to-0.4.md).

The following example uses a rootless Podman connection with a read-only root,
no network and required memory and process limits. The image must already exist
on the connection, and the memory and pids cgroup controllers must be delegated.
Replace `podman-machine-default` with your configured connection name.

```python
import asyncio

from isolattice import (
    Capability,
    ExecutionRequest,
    PodmanBackend,
    PodmanBackendConfiguration,
    Sandbox,
    SandboxConfiguration,
    SandboxCreateRequest,
    SandboxPolicy,
)


async def main() -> None:
    backend = PodmanBackend(
        PodmanBackendConfiguration(
            connection="podman-machine-default", image="docker.io/library/alpine:3.22"
        )
    )
    policy = SandboxPolicy(
        memory_bytes=128 * 1024 * 1024,
        process_limit=32,
        required_capabilities=(Capability.MEMORY_LIMIT, Capability.PROCESS_LIMIT),
    )
    request = ExecutionRequest(
        argv=(
            "/bin/sh",
            "-c",
            "echo hello from $(hostname); wget -q -T 2 -O- http://example.com || echo network: blocked",
        ),
        timeout=10,
    )
    async with (
        Sandbox(SandboxConfiguration(backend=backend)) as sandbox,
        await sandbox.create(SandboxCreateRequest(policy=policy)) as instance,
    ):
        result = await instance.run(request)
    print(result.stdout.decode(), end="")
    print("exit code:", result.exit_code)
    print("termination:", result.termination.state)


asyncio.run(main())
```

Example output:

```text
hello from 33a5a6dd24ba
network: blocked
exit code: 0
termination: terminated
```

If the required controllers are unavailable, the policy is rejected:

```text
isolattice.errors.SandboxCapabilityError: resource limits require delegated controllers: memory, pids
```

Isolattice does not pull images. Podman workloads receive only the environment
provided by the caller; set `PATH` explicitly or use absolute executable paths.
The [quickstart](https://github.com/smuniharish/isolattice/blob/main/docs/getting-started/quickstart.md)
covers streaming, cancellation and additional backends.

## Extensibility

Extension points are abstract base classes supplied explicitly by the
application. Plugins are not discovered or loaded implicitly.

- **`ArtifactStore`** stores snapshots and checkpoints. Isolattice creates and
  verifies their integrity manifests; `isolattice.testing.check_artifact_store`
  checks custom stores against the contract.
- **`EventSink`** receives typed lifecycle events without workload output or
  secrets.
- **`CommandRunner`** controls invocation of `podman`, `docker` and `kubectl`.
- **`Backend`**, **`BackendSession`** and **`TerminationDriver`** provide
  integration points for additional isolation technologies.

See [custom integrations](https://github.com/smuniharish/isolattice/blob/main/docs/guides/custom-integrations.md)
and [custom backends](https://github.com/smuniharish/isolattice/blob/main/docs/guides/custom-backend.md).

## Downloads

<p>
  <a href="https://clickpy.clickhouse.com/dashboard/isolattice"><img class="off-glb" src="https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Fsql-clickhouse.clickhouse.com%2F%3Fuser%3Ddemo%26query%3DSELECT%2Bsum%2528count%2529%2Bv%2BFROM%2Bpypi.pypi_downloads_per_day%2BWHERE%2Bproject%253D%2527isolattice%2527%2BFORMAT%2BJSON&amp;query=%24.data%5B0%5D.v&amp;label=downloads&amp;color=blue&amp;cacheSeconds=3600" alt="Total downloads"></a>
  <a href="https://clickpy.clickhouse.com/dashboard/isolattice"><img class="off-glb" src="https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Fsql-clickhouse.clickhouse.com%2F%3Fuser%3Ddemo%26query%3DSELECT%2Bsum%2528count%2529%2Bv%2BFROM%2Bpypi.pypi_downloads_per_day%2BWHERE%2Bproject%253D%2527isolattice%2527%2BAND%2Bdate%2B%253E%253D%2BtoStartOfWeek%2528today%2528%2529%252C%2B1%2529%2BFORMAT%2BJSON&amp;query=%24.data%5B0%5D.v&amp;label=this+week&amp;color=blue&amp;cacheSeconds=3600" alt="Downloads this week"></a>
  <a href="https://clickpy.clickhouse.com/dashboard/isolattice"><img class="off-glb" src="https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Fsql-clickhouse.clickhouse.com%2F%3Fuser%3Ddemo%26query%3DSELECT%2Bsum%2528count%2529%2Bv%2BFROM%2Bpypi.pypi_downloads_per_day%2BWHERE%2Bproject%253D%2527isolattice%2527%2BAND%2Bdate%2B%253E%253D%2BtoStartOfMonth%2528today%2528%2529%2529%2BFORMAT%2BJSON&amp;query=%24.data%5B0%5D.v&amp;label=this+month&amp;color=blue&amp;cacheSeconds=3600" alt="Downloads this month"></a>
  <a href="https://clickpy.clickhouse.com/dashboard/isolattice"><img class="off-glb" src="https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Fsql-clickhouse.clickhouse.com%2F%3Fuser%3Ddemo%26query%3DSELECT%2Bsum%2528count%2529%2Bv%2BFROM%2Bpypi.pypi_downloads_per_day%2BWHERE%2Bproject%253D%2527isolattice%2527%2BAND%2Bdate%2B%253E%253D%2BtoStartOfYear%2528today%2528%2529%2529%2BFORMAT%2BJSON&amp;query=%24.data%5B0%5D.v&amp;label=this+year&amp;color=blue&amp;cacheSeconds=3600" alt="Downloads this year"></a>
</p>
<p>
  <a href="https://clickpy.clickhouse.com/dashboard/isolattice"><img class="off-glb" src="https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Fsql-clickhouse.clickhouse.com%2F%3Fuser%3Ddemo%26query%3DSELECT%2BarrayStringConcat%2528groupArray%2528concat%2528toString%2528y%2529%252C%2B%2527%253A%2B%2527%252C%2BtoString%2528c%2529%2529%2529%252C%2B%2527%2B%257C%2B%2527%2529%2Bv%2BFROM%2B%2528SELECT%2BtoYear%2528date%2529%2By%252C%2Bsum%2528count%2529%2Bc%2BFROM%2Bpypi.pypi_downloads_per_day%2BWHERE%2Bproject%253D%2527isolattice%2527%2BGROUP%2BBY%2By%2BORDER%2BBY%2By%2529%2BFORMAT%2BJSON&amp;query=%24.data%5B0%5D.v&amp;label=by+year&amp;color=blue&amp;cacheSeconds=3600" alt="Downloads by year"></a>
  <a href="https://clickpy.clickhouse.com/dashboard/isolattice"><img class="off-glb" src="https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Fsql-clickhouse.clickhouse.com%2F%3Fuser%3Ddemo%26query%3DSELECT%2BarrayStringConcat%2528groupArray%2528concat%2528country_code%252C%2B%2527%2B%2527%252C%2BtoString%2528c%2529%2529%2529%252C%2B%2527%2B%257C%2B%2527%2529%2Bv%2BFROM%2B%2528SELECT%2Bcountry_code%252C%2Bsum%2528count%2529%2Bc%2BFROM%2Bpypi.pypi_downloads_per_day_by_version_by_country%2BWHERE%2Bproject%253D%2527isolattice%2527%2BAND%2Bsubstring%2528country_code%252C%2B1%252C%2B1%2529%2BBETWEEN%2B%2527A%2527%2BAND%2B%2527A%2527%2BGROUP%2BBY%2Bcountry_code%2BORDER%2BBY%2Bc%2BDESC%252C%2Bcountry_code%2BASC%2529%2BFORMAT%2BJSON&amp;query=%24.data%5B0%5D.v&amp;label=countries+A&amp;color=blue&amp;cacheSeconds=3600" alt="Downloads by country A"></a>
  <a href="https://clickpy.clickhouse.com/dashboard/isolattice"><img class="off-glb" src="https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Fsql-clickhouse.clickhouse.com%2F%3Fuser%3Ddemo%26query%3DSELECT%2BarrayStringConcat%2528groupArray%2528concat%2528country_code%252C%2B%2527%2B%2527%252C%2BtoString%2528c%2529%2529%2529%252C%2B%2527%2B%257C%2B%2527%2529%2Bv%2BFROM%2B%2528SELECT%2Bcountry_code%252C%2Bsum%2528count%2529%2Bc%2BFROM%2Bpypi.pypi_downloads_per_day_by_version_by_country%2BWHERE%2Bproject%253D%2527isolattice%2527%2BAND%2Bsubstring%2528country_code%252C%2B1%252C%2B1%2529%2BBETWEEN%2B%2527B%2527%2BAND%2B%2527B%2527%2BGROUP%2BBY%2Bcountry_code%2BORDER%2BBY%2Bc%2BDESC%252C%2Bcountry_code%2BASC%2529%2BFORMAT%2BJSON&amp;query=%24.data%5B0%5D.v&amp;label=countries+B&amp;color=blue&amp;cacheSeconds=3600" alt="Downloads by country B"></a>
  <a href="https://clickpy.clickhouse.com/dashboard/isolattice"><img class="off-glb" src="https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Fsql-clickhouse.clickhouse.com%2F%3Fuser%3Ddemo%26query%3DSELECT%2BarrayStringConcat%2528groupArray%2528concat%2528country_code%252C%2B%2527%2B%2527%252C%2BtoString%2528c%2529%2529%2529%252C%2B%2527%2B%257C%2B%2527%2529%2Bv%2BFROM%2B%2528SELECT%2Bcountry_code%252C%2Bsum%2528count%2529%2Bc%2BFROM%2Bpypi.pypi_downloads_per_day_by_version_by_country%2BWHERE%2Bproject%253D%2527isolattice%2527%2BAND%2Bsubstring%2528country_code%252C%2B1%252C%2B1%2529%2BBETWEEN%2B%2527C%2527%2BAND%2B%2527C%2527%2BGROUP%2BBY%2Bcountry_code%2BORDER%2BBY%2Bc%2BDESC%252C%2Bcountry_code%2BASC%2529%2BFORMAT%2BJSON&amp;query=%24.data%5B0%5D.v&amp;label=countries+C&amp;color=blue&amp;cacheSeconds=3600" alt="Downloads by country C"></a>
  <a href="https://clickpy.clickhouse.com/dashboard/isolattice"><img class="off-glb" src="https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Fsql-clickhouse.clickhouse.com%2F%3Fuser%3Ddemo%26query%3DSELECT%2BarrayStringConcat%2528groupArray%2528concat%2528country_code%252C%2B%2527%2B%2527%252C%2BtoString%2528c%2529%2529%2529%252C%2B%2527%2B%257C%2B%2527%2529%2Bv%2BFROM%2B%2528SELECT%2Bcountry_code%252C%2Bsum%2528count%2529%2Bc%2BFROM%2Bpypi.pypi_downloads_per_day_by_version_by_country%2BWHERE%2Bproject%253D%2527isolattice%2527%2BAND%2Bsubstring%2528country_code%252C%2B1%252C%2B1%2529%2BBETWEEN%2B%2527D%2527%2BAND%2B%2527D%2527%2BGROUP%2BBY%2Bcountry_code%2BORDER%2BBY%2Bc%2BDESC%252C%2Bcountry_code%2BASC%2529%2BFORMAT%2BJSON&amp;query=%24.data%5B0%5D.v&amp;label=countries+D&amp;color=blue&amp;cacheSeconds=3600" alt="Downloads by country D"></a>
  <a href="https://clickpy.clickhouse.com/dashboard/isolattice"><img class="off-glb" src="https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Fsql-clickhouse.clickhouse.com%2F%3Fuser%3Ddemo%26query%3DSELECT%2BarrayStringConcat%2528groupArray%2528concat%2528country_code%252C%2B%2527%2B%2527%252C%2BtoString%2528c%2529%2529%2529%252C%2B%2527%2B%257C%2B%2527%2529%2Bv%2BFROM%2B%2528SELECT%2Bcountry_code%252C%2Bsum%2528count%2529%2Bc%2BFROM%2Bpypi.pypi_downloads_per_day_by_version_by_country%2BWHERE%2Bproject%253D%2527isolattice%2527%2BAND%2Bsubstring%2528country_code%252C%2B1%252C%2B1%2529%2BBETWEEN%2B%2527E%2527%2BAND%2B%2527F%2527%2BGROUP%2BBY%2Bcountry_code%2BORDER%2BBY%2Bc%2BDESC%252C%2Bcountry_code%2BASC%2529%2BFORMAT%2BJSON&amp;query=%24.data%5B0%5D.v&amp;label=countries+E-F&amp;color=blue&amp;cacheSeconds=3600" alt="Downloads by country E-F"></a>
  <a href="https://clickpy.clickhouse.com/dashboard/isolattice"><img class="off-glb" src="https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Fsql-clickhouse.clickhouse.com%2F%3Fuser%3Ddemo%26query%3DSELECT%2BarrayStringConcat%2528groupArray%2528concat%2528country_code%252C%2B%2527%2B%2527%252C%2BtoString%2528c%2529%2529%2529%252C%2B%2527%2B%257C%2B%2527%2529%2Bv%2BFROM%2B%2528SELECT%2Bcountry_code%252C%2Bsum%2528count%2529%2Bc%2BFROM%2Bpypi.pypi_downloads_per_day_by_version_by_country%2BWHERE%2Bproject%253D%2527isolattice%2527%2BAND%2Bsubstring%2528country_code%252C%2B1%252C%2B1%2529%2BBETWEEN%2B%2527G%2527%2BAND%2B%2527G%2527%2BGROUP%2BBY%2Bcountry_code%2BORDER%2BBY%2Bc%2BDESC%252C%2Bcountry_code%2BASC%2529%2BFORMAT%2BJSON&amp;query=%24.data%5B0%5D.v&amp;label=countries+G&amp;color=blue&amp;cacheSeconds=3600" alt="Downloads by country G"></a>
  <a href="https://clickpy.clickhouse.com/dashboard/isolattice"><img class="off-glb" src="https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Fsql-clickhouse.clickhouse.com%2F%3Fuser%3Ddemo%26query%3DSELECT%2BarrayStringConcat%2528groupArray%2528concat%2528country_code%252C%2B%2527%2B%2527%252C%2BtoString%2528c%2529%2529%2529%252C%2B%2527%2B%257C%2B%2527%2529%2Bv%2BFROM%2B%2528SELECT%2Bcountry_code%252C%2Bsum%2528count%2529%2Bc%2BFROM%2Bpypi.pypi_downloads_per_day_by_version_by_country%2BWHERE%2Bproject%253D%2527isolattice%2527%2BAND%2Bsubstring%2528country_code%252C%2B1%252C%2B1%2529%2BBETWEEN%2B%2527H%2527%2BAND%2B%2527H%2527%2BGROUP%2BBY%2Bcountry_code%2BORDER%2BBY%2Bc%2BDESC%252C%2Bcountry_code%2BASC%2529%2BFORMAT%2BJSON&amp;query=%24.data%5B0%5D.v&amp;label=countries+H&amp;color=blue&amp;cacheSeconds=3600" alt="Downloads by country H"></a>
  <a href="https://clickpy.clickhouse.com/dashboard/isolattice"><img class="off-glb" src="https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Fsql-clickhouse.clickhouse.com%2F%3Fuser%3Ddemo%26query%3DSELECT%2BarrayStringConcat%2528groupArray%2528concat%2528country_code%252C%2B%2527%2B%2527%252C%2BtoString%2528c%2529%2529%2529%252C%2B%2527%2B%257C%2B%2527%2529%2Bv%2BFROM%2B%2528SELECT%2Bcountry_code%252C%2Bsum%2528count%2529%2Bc%2BFROM%2Bpypi.pypi_downloads_per_day_by_version_by_country%2BWHERE%2Bproject%253D%2527isolattice%2527%2BAND%2Bsubstring%2528country_code%252C%2B1%252C%2B1%2529%2BBETWEEN%2B%2527I%2527%2BAND%2B%2527I%2527%2BGROUP%2BBY%2Bcountry_code%2BORDER%2BBY%2Bc%2BDESC%252C%2Bcountry_code%2BASC%2529%2BFORMAT%2BJSON&amp;query=%24.data%5B0%5D.v&amp;label=countries+I&amp;color=blue&amp;cacheSeconds=3600" alt="Downloads by country I"></a>
  <a href="https://clickpy.clickhouse.com/dashboard/isolattice"><img class="off-glb" src="https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Fsql-clickhouse.clickhouse.com%2F%3Fuser%3Ddemo%26query%3DSELECT%2BarrayStringConcat%2528groupArray%2528concat%2528country_code%252C%2B%2527%2B%2527%252C%2BtoString%2528c%2529%2529%2529%252C%2B%2527%2B%257C%2B%2527%2529%2Bv%2BFROM%2B%2528SELECT%2Bcountry_code%252C%2Bsum%2528count%2529%2Bc%2BFROM%2Bpypi.pypi_downloads_per_day_by_version_by_country%2BWHERE%2Bproject%253D%2527isolattice%2527%2BAND%2Bsubstring%2528country_code%252C%2B1%252C%2B1%2529%2BBETWEEN%2B%2527J%2527%2BAND%2B%2527J%2527%2BGROUP%2BBY%2Bcountry_code%2BORDER%2BBY%2Bc%2BDESC%252C%2Bcountry_code%2BASC%2529%2BFORMAT%2BJSON&amp;query=%24.data%5B0%5D.v&amp;label=countries+J&amp;color=blue&amp;cacheSeconds=3600" alt="Downloads by country J"></a>
  <a href="https://clickpy.clickhouse.com/dashboard/isolattice"><img class="off-glb" src="https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Fsql-clickhouse.clickhouse.com%2F%3Fuser%3Ddemo%26query%3DSELECT%2BarrayStringConcat%2528groupArray%2528concat%2528country_code%252C%2B%2527%2B%2527%252C%2BtoString%2528c%2529%2529%2529%252C%2B%2527%2B%257C%2B%2527%2529%2Bv%2BFROM%2B%2528SELECT%2Bcountry_code%252C%2Bsum%2528count%2529%2Bc%2BFROM%2Bpypi.pypi_downloads_per_day_by_version_by_country%2BWHERE%2Bproject%253D%2527isolattice%2527%2BAND%2Bsubstring%2528country_code%252C%2B1%252C%2B1%2529%2BBETWEEN%2B%2527K%2527%2BAND%2B%2527K%2527%2BGROUP%2BBY%2Bcountry_code%2BORDER%2BBY%2Bc%2BDESC%252C%2Bcountry_code%2BASC%2529%2BFORMAT%2BJSON&amp;query=%24.data%5B0%5D.v&amp;label=countries+K&amp;color=blue&amp;cacheSeconds=3600" alt="Downloads by country K"></a>
  <a href="https://clickpy.clickhouse.com/dashboard/isolattice"><img class="off-glb" src="https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Fsql-clickhouse.clickhouse.com%2F%3Fuser%3Ddemo%26query%3DSELECT%2BarrayStringConcat%2528groupArray%2528concat%2528country_code%252C%2B%2527%2B%2527%252C%2BtoString%2528c%2529%2529%2529%252C%2B%2527%2B%257C%2B%2527%2529%2Bv%2BFROM%2B%2528SELECT%2Bcountry_code%252C%2Bsum%2528count%2529%2Bc%2BFROM%2Bpypi.pypi_downloads_per_day_by_version_by_country%2BWHERE%2Bproject%253D%2527isolattice%2527%2BAND%2Bsubstring%2528country_code%252C%2B1%252C%2B1%2529%2BBETWEEN%2B%2527L%2527%2BAND%2B%2527M%2527%2BGROUP%2BBY%2Bcountry_code%2BORDER%2BBY%2Bc%2BDESC%252C%2Bcountry_code%2BASC%2529%2BFORMAT%2BJSON&amp;query=%24.data%5B0%5D.v&amp;label=countries+L-M&amp;color=blue&amp;cacheSeconds=3600" alt="Downloads by country L-M"></a>
  <a href="https://clickpy.clickhouse.com/dashboard/isolattice"><img class="off-glb" src="https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Fsql-clickhouse.clickhouse.com%2F%3Fuser%3Ddemo%26query%3DSELECT%2BarrayStringConcat%2528groupArray%2528concat%2528country_code%252C%2B%2527%2B%2527%252C%2BtoString%2528c%2529%2529%2529%252C%2B%2527%2B%257C%2B%2527%2529%2Bv%2BFROM%2B%2528SELECT%2Bcountry_code%252C%2Bsum%2528count%2529%2Bc%2BFROM%2Bpypi.pypi_downloads_per_day_by_version_by_country%2BWHERE%2Bproject%253D%2527isolattice%2527%2BAND%2Bsubstring%2528country_code%252C%2B1%252C%2B1%2529%2BBETWEEN%2B%2527N%2527%2BAND%2B%2527O%2527%2BGROUP%2BBY%2Bcountry_code%2BORDER%2BBY%2Bc%2BDESC%252C%2Bcountry_code%2BASC%2529%2BFORMAT%2BJSON&amp;query=%24.data%5B0%5D.v&amp;label=countries+N-O&amp;color=blue&amp;cacheSeconds=3600" alt="Downloads by country N-O"></a>
  <a href="https://clickpy.clickhouse.com/dashboard/isolattice"><img class="off-glb" src="https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Fsql-clickhouse.clickhouse.com%2F%3Fuser%3Ddemo%26query%3DSELECT%2BarrayStringConcat%2528groupArray%2528concat%2528country_code%252C%2B%2527%2B%2527%252C%2BtoString%2528c%2529%2529%2529%252C%2B%2527%2B%257C%2B%2527%2529%2Bv%2BFROM%2B%2528SELECT%2Bcountry_code%252C%2Bsum%2528count%2529%2Bc%2BFROM%2Bpypi.pypi_downloads_per_day_by_version_by_country%2BWHERE%2Bproject%253D%2527isolattice%2527%2BAND%2Bsubstring%2528country_code%252C%2B1%252C%2B1%2529%2BBETWEEN%2B%2527P%2527%2BAND%2B%2527Q%2527%2BGROUP%2BBY%2Bcountry_code%2BORDER%2BBY%2Bc%2BDESC%252C%2Bcountry_code%2BASC%2529%2BFORMAT%2BJSON&amp;query=%24.data%5B0%5D.v&amp;label=countries+P-Q&amp;color=blue&amp;cacheSeconds=3600" alt="Downloads by country P-Q"></a>
  <a href="https://clickpy.clickhouse.com/dashboard/isolattice"><img class="off-glb" src="https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Fsql-clickhouse.clickhouse.com%2F%3Fuser%3Ddemo%26query%3DSELECT%2BarrayStringConcat%2528groupArray%2528concat%2528country_code%252C%2B%2527%2B%2527%252C%2BtoString%2528c%2529%2529%2529%252C%2B%2527%2B%257C%2B%2527%2529%2Bv%2BFROM%2B%2528SELECT%2Bcountry_code%252C%2Bsum%2528count%2529%2Bc%2BFROM%2Bpypi.pypi_downloads_per_day_by_version_by_country%2BWHERE%2Bproject%253D%2527isolattice%2527%2BAND%2Bsubstring%2528country_code%252C%2B1%252C%2B1%2529%2BBETWEEN%2B%2527R%2527%2BAND%2B%2527R%2527%2BGROUP%2BBY%2Bcountry_code%2BORDER%2BBY%2Bc%2BDESC%252C%2Bcountry_code%2BASC%2529%2BFORMAT%2BJSON&amp;query=%24.data%5B0%5D.v&amp;label=countries+R&amp;color=blue&amp;cacheSeconds=3600" alt="Downloads by country R"></a>
  <a href="https://clickpy.clickhouse.com/dashboard/isolattice"><img class="off-glb" src="https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Fsql-clickhouse.clickhouse.com%2F%3Fuser%3Ddemo%26query%3DSELECT%2BarrayStringConcat%2528groupArray%2528concat%2528country_code%252C%2B%2527%2B%2527%252C%2BtoString%2528c%2529%2529%2529%252C%2B%2527%2B%257C%2B%2527%2529%2Bv%2BFROM%2B%2528SELECT%2Bcountry_code%252C%2Bsum%2528count%2529%2Bc%2BFROM%2Bpypi.pypi_downloads_per_day_by_version_by_country%2BWHERE%2Bproject%253D%2527isolattice%2527%2BAND%2Bsubstring%2528country_code%252C%2B1%252C%2B1%2529%2BBETWEEN%2B%2527S%2527%2BAND%2B%2527S%2527%2BGROUP%2BBY%2Bcountry_code%2BORDER%2BBY%2Bc%2BDESC%252C%2Bcountry_code%2BASC%2529%2BFORMAT%2BJSON&amp;query=%24.data%5B0%5D.v&amp;label=countries+S&amp;color=blue&amp;cacheSeconds=3600" alt="Downloads by country S"></a>
  <a href="https://clickpy.clickhouse.com/dashboard/isolattice"><img class="off-glb" src="https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Fsql-clickhouse.clickhouse.com%2F%3Fuser%3Ddemo%26query%3DSELECT%2BarrayStringConcat%2528groupArray%2528concat%2528country_code%252C%2B%2527%2B%2527%252C%2BtoString%2528c%2529%2529%2529%252C%2B%2527%2B%257C%2B%2527%2529%2Bv%2BFROM%2B%2528SELECT%2Bcountry_code%252C%2Bsum%2528count%2529%2Bc%2BFROM%2Bpypi.pypi_downloads_per_day_by_version_by_country%2BWHERE%2Bproject%253D%2527isolattice%2527%2BAND%2Bsubstring%2528country_code%252C%2B1%252C%2B1%2529%2BBETWEEN%2B%2527T%2527%2BAND%2B%2527T%2527%2BGROUP%2BBY%2Bcountry_code%2BORDER%2BBY%2Bc%2BDESC%252C%2Bcountry_code%2BASC%2529%2BFORMAT%2BJSON&amp;query=%24.data%5B0%5D.v&amp;label=countries+T&amp;color=blue&amp;cacheSeconds=3600" alt="Downloads by country T"></a>
  <a href="https://clickpy.clickhouse.com/dashboard/isolattice"><img class="off-glb" src="https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Fsql-clickhouse.clickhouse.com%2F%3Fuser%3Ddemo%26query%3DSELECT%2BarrayStringConcat%2528groupArray%2528concat%2528country_code%252C%2B%2527%2B%2527%252C%2BtoString%2528c%2529%2529%2529%252C%2B%2527%2B%257C%2B%2527%2529%2Bv%2BFROM%2B%2528SELECT%2Bcountry_code%252C%2Bsum%2528count%2529%2Bc%2BFROM%2Bpypi.pypi_downloads_per_day_by_version_by_country%2BWHERE%2Bproject%253D%2527isolattice%2527%2BAND%2B%2528substring%2528country_code%252C%2B1%252C%2B1%2529%2BBETWEEN%2B%2527U%2527%2BAND%2B%2527Z%2527%2BOR%2BNOT%2Bmatch%2528country_code%252C%2B%2527%255E%255BA-Z%255D%2527%2529%2529%2BGROUP%2BBY%2Bcountry_code%2BORDER%2BBY%2Bc%2BDESC%252C%2Bcountry_code%2BASC%2529%2BFORMAT%2BJSON&amp;query=%24.data%5B0%5D.v&amp;label=countries+U-Z&amp;color=blue&amp;cacheSeconds=3600" alt="Downloads by country U-Z"></a>
</p>

These badges use the [ClickHouse public PyPI dataset](https://clickpy.clickhouse.com/).
The dataset refreshes daily, so counts may be about a day behind. Shields caches
badge images for up to an hour, and GitHub may also cache them. Weeks start on
Monday (UTC). Explore interactive charts on the
[ClickPy dashboard](https://clickpy.clickhouse.com/dashboard/isolattice).

## Examples

The [`examples/`](https://github.com/smuniharish/isolattice/tree/main/examples)
directory contains runnable programs exercised by live tests on configured
backends:

- [First sandbox on Podman](https://github.com/smuniharish/isolattice/blob/main/examples/01-getting-started/podman_hello.py)
- [Resource limits and instance budgets](https://github.com/smuniharish/isolattice/tree/main/examples/04-resource-management)
- [Streaming and cancellation](https://github.com/smuniharish/isolattice/blob/main/examples/06-async-and-cancellation/podman_stream_cancel.py)
- [Linux namespaces and Windows AppContainer](https://github.com/smuniharish/isolattice/tree/main/examples/08-native-backends)
- [Docker API](https://github.com/smuniharish/isolattice/blob/main/examples/09-container-integrations/docker_isolated_run.py)
  and [Kubernetes](https://github.com/smuniharish/isolattice/blob/main/examples/10-kubernetes/kubernetes_isolated_run.py)
- [Workspace and container snapshots](https://github.com/smuniharish/isolattice/tree/main/examples/12-snapshots)
- [CRIU checkpoints](https://github.com/smuniharish/isolattice/blob/main/examples/13-checkpoints/podman_checkpoint.py)
- [Failure handling](https://github.com/smuniharish/isolattice/blob/main/examples/18-failure-scenarios/podman_failures.py)

## Planned enhancements

The following enhancements are proposed and are not available today. No
delivery date is committed.

- **Restore into a live process:** CRIU restore creates a new process tree; it
  does not merge checkpoint state into an already-running process. Supporting
  this requires a different restore mechanism or backend.
- **Rootless checkpoints:** The current Podman/CRIU path requires a rootful
  engine. Rootless support would require a verified privilege and containment
  model; see the [CRIU Podman guide](https://www.criu.org/Podman).
- **Keep TCP connections on runc:** the tested runc restore path cannot
  re-establish these connections and leaves loopback down. The option is
  supported only on crun; runc support depends on a compatible upstream runtime
  or a separately validated restore path.

See [feature coverage](https://github.com/smuniharish/isolattice/blob/main/docs/development/feature-coverage.md)
and the [architecture review](https://github.com/smuniharish/isolattice/blob/main/docs/development/architecture-review.md)
for the full feature ledger, other proposed enhancements and backend limitations.

## Documentation

Documentation source: **[docs on GitHub](https://github.com/smuniharish/isolattice/tree/main/docs)**.
The configured hosted documentation URL currently returns 404.

- [Getting started](https://github.com/smuniharish/isolattice/blob/main/docs/getting-started/index.md)
- [Concepts](https://github.com/smuniharish/isolattice/blob/main/docs/concepts/introduction.md)
- [Backends](https://github.com/smuniharish/isolattice/blob/main/docs/backends/podman.md)
- [Security model and guarantees](https://github.com/smuniharish/isolattice/blob/main/docs/security/guarantees.md)
- [Architecture](https://github.com/smuniharish/isolattice/blob/main/docs/architecture/02-architecture-overview.md)
- [API reference](https://github.com/smuniharish/isolattice/blob/main/docs/api/index.md)

Two [Agent Skills](https://github.com/smuniharish/isolattice/blob/main/docs/agent-skills/index.md)
provide guidance for coding agents such as Claude Code, Codex, Cursor and GitHub
Copilot. `isolattice` covers backend execution and fail-closed policies;
`isolattice-extend` covers custom stores, event sinks, runners and backends:

```bash
npx skills add smuniharish/isolattice
```

Changes are listed in the
[changelog](https://github.com/smuniharish/isolattice/blob/main/CHANGELOG.md).

## Contributing

Contributions are welcome. See
[CONTRIBUTING.md](https://github.com/smuniharish/isolattice/blob/main/CONTRIBUTING.md)
for the development setup and checks, and
[SECURITY.md](https://github.com/smuniharish/isolattice/blob/main/SECURITY.md)
to report a vulnerability.

## License

Apache License 2.0. See
[LICENSE](https://github.com/smuniharish/isolattice/blob/main/LICENSE).
