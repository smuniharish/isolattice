# 21. Packaging and distribution

## Package

| Property | Value |
| --- | --- |
| Distribution name | `isolattice` |
| Version | `0.1.0` |
| Development status | Production/Stable |
| Build backend | `uv_build>=0.13.7,<0.14` |
| Source layout | `src/isolattice`, with `py.typed` |
| Python | `>=3.12`; classifiers for 3.12, 3.13, 3.14 and 3.15 |
| Runtime dependencies | None |
| License | Apache-2.0 |

![Packaging from source to installed package](../assets/diagrams/packaging-flow.png)

## Extras

| Extra | Installs | Enables |
| --- | --- | --- |
| `s3` | `aiobotocore>=3.10.0,<4` | `S3ArtifactStore` |
| `otel` | `opentelemetry-api` and `opentelemetry-sdk` | Metrics and tracing event sinks |
| `fastapi` | `fastapi` and `httpx2` | FastAPI example and test client |
| `signing` | `cryptography` | Ed25519 artifact signatures |
| `remote` | `aiohttp` | Remote service and client |
| `all` | All extras above | Every optional feature |

From a source checkout:

```text
python -m pip install .
python -m pip install ".[s3]"
```

Backends need no extra. They use the standard library, operating system interfaces
and the engine clients (`podman`, `docker`, `kubectl`) installed on the host.

## Build

```text
uv build
```

`uv build` produces a wheel and a source distribution with the `uv_build` backend.
Development dependencies live in dependency groups (`test`, `lint`, `types`, `docs`,
and `dev`, the default), not in extras, so they never reach users.

## Platforms

The pure-Python wheel installs on Linux, Windows and macOS. Backend availability
depends on the host: the Linux and Windows backends need their operating system, and
container backends need a reachable engine or cluster. The macOS Seatbelt backend
needs macOS. CI runs the core suite on
every GitHub-hosted Linux, Windows and macOS image with Python 3.12 to 3.15, and on
other Linux distributions and the BSDs; see
[tested platforms](../reference/tested-platforms.md).

## Release

Publishing is a manual maintainer step, not a CI workflow, and follows the
validation in the [testing strategy](20-testing-strategy.md). A version number never
implies protection beyond each backend's documented threat model.
See the [installation guide](../getting-started/installation.md) and the
[changelog](https://github.com/smuniharish/isolattice/blob/main/CHANGELOG.md).

Source metadata uses `Development Status :: 5 - Production/Stable` for package
maturity. This classification does not certify individual backends or workloads:
hostile multi-tenant use is not certified, and independent third-party security
review is outstanding. See the [architecture review](../development/architecture-review.md)
for planned enhancements and technical constraints.
