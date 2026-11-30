# 22. Architecture decision records

## Workflow

The register below records each architecture decision and its status. An accepted
decision is a design constraint; it is not proof of implementation or of security.
Implementation status is tracked in the
[feature coverage](../development/feature-coverage.md) ledger.

![ADR lifecycle from proposal to implementation](../assets/diagrams/adr-lifecycle.png)

A new or changed decision records:

- context and the problem to solve;
- maintained libraries and operating system primitives considered, and alternatives;
- the decision and its consequences for guarantees, capability reports and failure
  modes;
- validation: unit, property and live tests, and examples.

Changes to required policy semantics or containment identity need coordinated
updates to the API, capability reports, tests, examples and documentation. New
subsystems and new runtime dependencies need an architecture review and approval
before implementation; see the [architecture review](../development/architecture-review.md).

## Statuses

| Status | Meaning |
| --- | --- |
| Proposed | Under consideration; nothing is implemented |
| Accepted | Approved design constraint |
| Implemented | Accepted and implemented with tests, examples and live evidence; never a claim of protection against kernel, engine or cluster exploits |
| Superseded | Replaced by a later decision |
| Rejected | Considered and declined |

## Register

| ID | Status | Decision |
| --- | --- | --- |
| ADR-001 | Implemented | One portable async API; enforcement is backend-specific; no synchronous execution API |
| ADR-002 | Superseded by ADR-007 | A documentation-only foundation stage before any runtime |
| ADR-003 | Implemented | Required guarantees fail closed; weaker settings need explicit policy acknowledgement; a backend is selected by constructing it and passing it to `Sandbox`, with no separate opt-in flag |
| ADR-004 | Accepted | Apache-2.0 license; no invented identity metadata |
| ADR-005 | Implemented | Zensical documentation site with mkdocstrings-python API reference and pre-rendered Mermaid diagrams |
| ADR-006 | Implemented | Frozen, validated dataclass models; no mandatory validation framework |
| ADR-007 | Implemented | Owned asyncio coordinators (`Sandbox`, `SandboxInstance`, `ExecutionHandle`); no global mutable registry |
| ADR-008 | Implemented | Authoritative boundary identity, confirmed emptiness and verified release before `terminated` |
| ADR-009 | Implemented | Extension points are abstract base classes passed as explicit instances; no entry points or plugin registry |
| ADR-010 | Implemented | Workload output is separate from redacted events; bounded queues and captures with truncation flags |
| ADR-011 | Implemented | Podman and Docker are distinct backends; Kubernetes is an independent Pod backend |
| ADR-012 | Superseded by ADR-018 | Use an async Kubernetes client library |
| ADR-013 | Implemented | Remote execution with server leases and durable idempotency; no transparent failover after acceptance |
| ADR-014 | Implemented | Cold workspace snapshots, container snapshots and live checkpoints are distinct kinds and formats |
| ADR-015 | Implemented | Explicit Podman connection and image; one owned container per execution |
| ADR-016 | Implemented | Rootless by default; rootful engines need `allow_rootful=True`, never automatic fallback; limits verified inside the boundary before exec |
| ADR-017 | Implemented | Allocation and start are cancellation-safe handoffs; accepted allocations are registered and unreturned clients reaped; cleanup has a hard `cleanup_deadline` with owned late cleanup |
| ADR-018 | Implemented | Kubernetes through the `kubectl` client and a `CommandRunner`, with UID-preconditioned deletion; no Kubernetes client dependency |
| ADR-019 | Implemented | Native backends use the standard library and `ctypes` with trusted launchers: Linux namespaces with a delegated cgroup, Windows Job Objects and AppContainers |
| ADR-020 | Implemented | Artifacts are sealed with SHA-256 manifests, never overwritten and verified after every fetch; S3 support is the optional `s3` extra using aiobotocore |
| ADR-021 | Implemented | Lifecycle events go to one synchronous, non-blocking `EventSink`; sink failures never change outcomes |
| ADR-022 | Implemented | Native macOS backend: a trusted launcher applies a deny-default Seatbelt profile with `sandbox_init`; process creation is denied, so the boundary is one process identified by PID and start time, supervised with kqueue and killed through a caller lifeline |
| ADR-023 | Implemented | Framework integrations are runnable examples composed from the public API (Starlette, asyncio, Jupyter, ML, data processing, LLM code, workers); the core has no framework adapters |
| ADR-024 | Implemented | Optional OpenTelemetry lifecycle event counter through an injected meter; finite event-kind attribute only |
| ADR-025 | Implemented | FastAPI integration uses its async lifespan and an injected backend; no FastAPI dependency in the core |
| ADR-026 | Implemented | Optional Ed25519 artifact signatures use injected async signer/verifier ABCs and caller-owned trust configuration |
| ADR-027 | Implemented | Kubernetes network restrictions use owned NetworkPolicies and an in-Pod canary before workload release; CNI and policy administration remain trusted |
| ADR-028 | Implemented | Boundary allocation and verified startup have a separate policy deadline; execution time begins after backend launch |
| ADR-029 | Implemented | Pools and restart supervision are composed from instances in the core; an instance is reused and a workload restarted only after verified termination |
| ADR-030 | Implemented | Extension points carry an integer contract version checked at class definition; implementations load by reference only from an explicit caller allowlist, refining ADR-009 without a registry |
| ADR-031 | Implemented | Preferred capabilities score selection and are refused when unmet unless explicitly accepted; evidence carries `observed_at` and resolvers can refuse stale evidence |
| ADR-032 | Implemented | Admission control is an injectable `ResourceController`; quotas reserve the worst case a policy permits and release only after verified cleanup |
| ADR-033 | Implemented | Signal-driven shutdown cancels an owned block so normal async cleanup runs; it never replaces backend parent-death guarantees |
| ADR-034 | Implemented | Checkpoints record their capture environment and backends refuse incompatible restores; a stopping checkpoint moves a workload, and the remote protocol carries checkpoints explicitly, never as transparent failover |

ADR-024 uses the OpenTelemetry Metrics API rather than coupling Isolattice to an
exporter or collector. The application owns provider, reader and exporter
configuration; the event sink records only the finite event kind to avoid
high-cardinality identifiers and workload data. The optional `otel` extra supplies
the API and SDK. Contract and SDK tests plus a live Podman example validate the
adapter; they do not qualify a telemetry pipeline or guarantee delivery. A custom
event sink remains injectable, so downstream packages can use their own telemetry
pipeline without replacing Isolattice internals.

ADR-025 keeps the integration in a runnable example rather than adding a
framework-specific adapter to the core. The ASGI lifespan owns `Sandbox` and
`SandboxInstance`; the backend is supplied by the application, and the example
executes only a fixed command. A live Podman test exercises request handling,
verified termination and lifespan cleanup. It is not a network-facing
code-execution service.

ADR-026 keeps signing optional and separates integrity from authenticity.
Isolattice never generates or persists keys: callers inject a signer and explicitly
pin verifier objects by key ID. Signed manifests are always verified before
restore; `require_signed_artifacts=True` also rejects unsigned manifests and
requires signing on publication. Ed25519 is provided by the optional `signing`
extra, while downstream packages can implement the ABCs for their key systems.
Unit tamper tests and a live Podman snapshot example validate the flow; they do
not qualify signer authorization, key custody, rotation or artifact
confidentiality.

ADR-030 answers the contract-versioning question. Every public ABC derives from
`ExtensionPoint`, whose `contract_version` is bumped on an incompatible change; an
implementation that pins another version fails with `TypeError` when its class is
defined rather than misbehaving later. ADR-009 still holds: nothing is discovered
through entry points or a registry. `load_trusted_plugin()` only resolves a
`module:Qualified.Name` reference the caller explicitly trusted, before importing
anything, and requires a concrete subclass of the requested extension point.
Policy validators, configuration providers and backend resolvers are additive and
can only refuse or choose: backend `prepare()` still enforces the policy.

Contract version 2 reflects retryable, identity-preserving backend session and
resource-claim cleanup. Unpinned implementations inherit the current version;
callers must audit them against the new obligations before trusting them.

## Open questions

1. Security qualification criteria, including independent adversarial review,
   before any claim about hostile workloads.
2. Windows broker and service exposure for AppContainer and restricted tokens.
3. Kubernetes node and container runtime verification beyond in-Pod probes and
   API-object deletion.
4. Artifact signer authorization and key rotation, confidentiality, and the CRIU
   restore compatibility matrix.
5. Resolved by ADR-030: extension-point contract versions and allowlisted loading.
