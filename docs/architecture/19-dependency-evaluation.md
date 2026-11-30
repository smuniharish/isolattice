# 19. Dependency evaluation

## Policy

The core package has no runtime dependencies. Platform enforcement uses operating
system primitives through the standard library (`asyncio`, `ctypes`, `tarfile`,
`hashlib`) and the trusted engine clients the user installs. A dependency is added
only when a maintained library is clearly safer than writing the code, after
evaluating maintenance, license, transitive dependencies, security history and
whether it can be optional.

## Runtime and optional dependencies

| Component | Used for | Decision |
| --- | --- | --- |
| Standard library | Runtime, models, termination, local store, events | Required; no third-party code |
| `ctypes` and system libraries | Linux `libc` and `libseccomp.so.2`; Windows `kernel32`, `kernelbase`, `advapi32` and `userenv` | Loaded only on the platform and by the backend that needs them |
| `podman`, `docker`, `kubectl` clients | Container backends | User-installed, invoked as argv vectors through a `CommandRunner`; never bundled |
| `aiobotocore>=3.10.0,<4` | `S3ArtifactStore`, extra `s3` | Accepted as optional |
| `opentelemetry-api>=1.45.2,<2` | `OpenTelemetryMetricsEventSink`, extra `otel` | Accepted as optional |
| `opentelemetry-sdk>=1.45.2,<2` | SDK for the `otel` extra and its example | Accepted as optional |
| `fastapi>=0.165.0,<1`, `httpx2>=2.17.0,<3` | FastAPI lifespan example and in-process test client, extra `fastapi` | Accepted as optional |
| `cryptography>=50.0.2,<51` | Ed25519 artifact signing and verification, extra `signing` | Accepted as optional |

### aiobotocore

- **Need:** an async S3 client with multipart uploads, streaming downloads and
  conditional writes for `S3ArtifactStore`.
- **Choice:** aiobotocore wraps botocore, the maintained AWS signing, endpoint and
  retry stack, and is natively asyncio. Alternatives were rejected: boto3 in worker
  threads would block threads per transfer, and a hand-written S3 client would
  re-implement request signing.
- **Cost:** botocore, aiohttp and their transitive dependencies. The locked
  versions are aiobotocore 3.10.0, botocore 1.43.117 and aiohttp 3.14.5.
- **Containment:** only the `s3` extra (and `all`) installs it, and it is imported
  only when an `S3ArtifactStore` performs an operation. The store creates a client
  per operation, writes with `If-None-Match: *`, keeps credentials out of `repr` and
  rejects client options that would override the endpoint, region or credentials.
- **License:** Apache-2.0, like Isolattice.

### FastAPI

- **Need:** demonstrate correct async ownership of a sandbox in an ASGI application's
  lifespan without adding framework-specific behavior to the core.
- **Choice:** use FastAPI's native lifespan API and in-process `TestClient`; the
  backend is explicitly injected. The example accepts no user-supplied command and
  does not start a network listener.
- **Cost:** FastAPI and HTTPX2 are installed only by the `fastapi` extra. The core
  imports neither package.
- **Secret handling:** HTTPX2 2.17 caches recent parsed URLs, including any embedded
  credentials. Do not put credentials in URLs; use the client's authentication
  mechanisms. See the [HTTPX2 2.17 release notes](https://github.com/pydantic/httpx2/releases/tag/v2.17.0).
- **Validation:** a live Podman example verifies a request, workload exit, boundary
  release and lifespan cleanup. It does not qualify a network-facing service or
  hostile-code workload.

### OpenTelemetry

- **Need:** record lifecycle event counts in an application-configured OpenTelemetry
  metrics pipeline without coupling the core package to an exporter or collector.
- **Choice:** use the maintained OpenTelemetry Metrics API and SDK. The sink accepts
  an injected `Meter`; an application configures its own provider, readers and
  exporters. A custom `EventSink` remains available for other telemetry.
- **Cost:** the `otel` extra adds the OpenTelemetry API and SDK, which is not imported
  by the core package. Exporter packages and collector configuration remain the
  application's responsibility.
- **Containment:** the counter carries only the finite event-kind attribute. It does
  not include sandbox or execution identifiers, event details, artifact keys or
  workload data. Metric export is not a durable audit log or a lifecycle guarantee.
- **License:** Apache-2.0, like Isolattice.

### Artifact signing

- **Need:** authenticate snapshot and checkpoint manifests so a caller can reject
  artifacts not signed by an explicitly trusted key.
- **Choice:** use the maintained `cryptography` Ed25519 primitives behind
  injectable asynchronous `ArtifactSigner` and `ArtifactVerifier` ABCs. The caller
  supplies private keys, key IDs and trusted public-key verifiers; Isolattice does
  not generate or persist key material. Downstream packages can implement the ABCs
  to use their own key-management service.
- **Cost:** `cryptography` and its platform wheels are installed only by the
  `signing` extra (and `all`). The core imports no cryptography code.
- **Containment:** signatures cover canonical manifest data, including the archive
  key and SHA-256 digest. Restore always verifies a present signature and can be
  configured to reject unsigned artifacts. Signatures do not provide encryption,
  authorize a workload or qualify a backend.
- **License:** Apache-2.0 OR BSD-3-Clause, compatible with the project license.

## Development tooling

Dependency groups in `pyproject.toml` (locked in `uv.lock`):

| Group | Tools |
| --- | --- |
| `test` | pytest, Hypothesis, coverage, pytest-cov, Markdown, PyYAML and skills-ref |
| `lint` | Ruff for linting and formatting |
| `types` | Pyrefly for static type checking, with `types-markdown` and `types-pyyaml` |
| `docs` | Zensical and mkdocstrings-python for the documentation site and API reference |

`dev` combines `test`, `lint` and `types` and is the default group. Markdown linting
uses `markdownlint-cli2` and diagrams are rendered with `@mermaid-js/mermaid-cli`;
both are Node.js tools installed globally, not project dependencies.

## Compatibility notes

The declared support floor remains Python 3.12. See `pyproject.toml` for direct
requirements and `uv.lock` for the resolved versions. The 2026-11-30
[PyPI](https://pypi.org/) review kept botocore 1.43.117 and python-dateutil
2.9.0.post0: botocore 1.44.15 and python-dateutil 4.0.0 exceed the requirements of
[aiobotocore 3.10.0](https://pypi.org/project/aiobotocore/3.10.0/).
Keep these indirect dependencies under the SDK's constraints rather than
overriding them to force upgrades.

## Review triggers

Re-evaluate a dependency when its major version changes, a security advisory affects
it, its maintenance stops or a smaller maintained alternative appears. New runtime
dependencies need an architecture decision; see the
[architecture decisions](22-architecture-decision-records.md).
