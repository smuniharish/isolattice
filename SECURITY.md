# Security policy

## Current status

The current source checkout implements Podman, Docker, Kubernetes, Linux namespace,
macOS Seatbelt, Windows AppContainer and Windows Job Object backends. The published
PyPI 0.1.1 release predates some source features; see
[installation](docs/getting-started/installation.md). Containers, Pods, namespaces
and AppContainers share the host (or node) kernel, and Seatbelt runs as the calling
user on the shared host kernel. Kernel, engine, runtime or cluster exploits are
outside the threat model; the engine, cluster, image and host are trusted. No backend
is certified for hostile multi-tenant use.

- Podman instance budgets and checkpoints work only on rootful engines.
- The Linux backend shares the host kernel and does not deny `ptrace` within
  its own sandbox.
- The AppContainer backend shares the interactive session and desktop;
  brokered system services remain reachable, and a caller crash leaves its
  profile behind.
- The Windows Job Object backend is **not a security boundary**: workloads keep
  the user's full filesystem, network and registry access and can escape
  through brokers such as WMI. Its restricted low-integrity token only blocks
  writes to medium-integrity objects.
- The Docker backend has live tests against Docker Engine and Podman's
  Docker-compatible API; Docker Desktop is not qualified.
- Kubernetes network restriction requires an explicitly configured probe image
  and a trusted enforcing CNI. Pod and policy deletion rely on the trusted control
  plane, node and runtime; API object absence alone does not prove node emptiness.
- Container snapshots contain everything the workload wrote to its root; protect
  them like workload data.
- Workspace quotas are backend-specific: Podman offers a memory-backed size-capped
  workspace; Kubernetes trusts its CSI driver; other workspaces may be unbounded.
- The macOS Seatbelt backend uses private, undocumented interfaces and admits one
  process per execution; capability probes and real host testing are required.

Rootless operation is the default requirement. Explicit rootful opt-in grants
the library greater engine authority and is not an equivalent security profile.
Code that may attempt kernel or engine exploits needs a VM or microVM boundary
around the whole sandbox host. See the
[Podman](docs/backends/podman.md), [Docker](docs/backends/docker.md),
[Kubernetes](docs/backends/kubernetes.md), [Linux](docs/backends/linux.md) and
[Windows](docs/backends/windows.md) and [macOS](docs/backends/macos.md)
backend limitations.

## Reporting

Do not publish exploit payloads, credentials or tenant data in public issues.
Use GitHub's private vulnerability reporting for this repository **if enabled**.
Enabling and verifying that channel is a maintainer gate before a runtime release;
no private reporting email is currently configured.

If private reporting is unavailable, open a non-sensitive issue requesting a
private channel, without vulnerability details. Maintainers must establish the
channel before receiving sensitive material.

## Future support and disclosure

Before releasing enforcement code, publish supported versions, a private contact,
response/disclosure policy, and backend-specific security qualifications.
Shared-kernel native/container isolation does not protect against host kernel
compromise. See the [threat model](docs/architecture/17-security-threat-model.md).
