# Tested platforms

Every push and pull request runs the
[CI workflow](https://github.com/smuniharish/isolattice/blob/main/.github/workflows/ci.yml).
GitHub starts all of its jobs at once and runs them in parallel, up to the account's
concurrency limit. This page lists what each job verifies. A platform appears here
only when a job checks it on every run.

## Core suite

The core suite covers the unit, property-based (Hypothesis), contract and skill
tests: policy validation, capability discovery, the lifecycle state machine, the
termination engine, bounded output, the artifact stores, snapshot manifests and
every backend's command and API contract. Warnings fail the run.

| Platform | Images | Python |
| --- | --- | --- |
| Ubuntu, x64 | 22.04, 24.04, 26.04 | 3.12, 3.13, 3.14, 3.15 |
| Ubuntu, arm64 | 22.04, 24.04, 26.04 | 3.12, 3.13, 3.14, 3.15 |
| Windows, x64 | Server 2022, Server 2025 | 3.12, 3.13, 3.14, 3.15 |
| Windows, arm64 | Windows 11 | 3.12, 3.13, 3.14, 3.15 |
| macOS, Apple silicon | 15, 26 | 3.12, 3.13, 3.14, 3.15 |
| macOS, Intel | 15, 26 | 3.12, 3.13, 3.14, 3.15 |
| glibc distributions | Debian stable, Fedora, AlmaLinux, Rocky Linux, Amazon Linux, openSUSE Leap, openSUSE Tumbleweed, Arch Linux | 3.12, 3.14 |
| musl distributions | Alpine, Void Linux | 3.12, 3.14 |
| BSD | FreeBSD, OpenBSD, NetBSD virtual machines | The system Python package |

The distribution containers run as an unprivileged user, so permission checks behave
as they do for real callers. The BSD jobs install the built wheel, not the source
tree. On Windows images the Job Object and AppContainer tests also run, because they
need no extra setup.

## Live backends

Live jobs provision a real engine, cluster or kernel feature and run the backend's
integration tests and example scripts against it. Each job fails if a configured
live test skips or if nothing runs. It also fails if a resource that Isolattice
labelled as its own is left behind.

| Job | Runner | What runs |
| --- | --- | --- |
| Live Podman | Ubuntu, Python 3.12 and 3.14 | Rootless engine, rootful engine with runc, delegated memory, CPU and pids limits, pod instance budgets, CRIU checkpoints and restore, whole-container snapshots, and the S3 artifact store against a disposable object store |
| Live Podman over SSH | Ubuntu, Python 3.14 | The Podman suite through an `ssh://` connection with a dedicated key and pinned host key, as with a remote engine |
| Live Docker Engine | Ubuntu | `DockerBackend` against the runner's Docker Engine |
| Live Kubernetes | Ubuntu | `KubernetesBackend` against a kind cluster with one control plane and two workers: Pods, Jobs, a least-privilege operator ServiceAccount, owned NetworkPolicies, node pinning and orphan recovery |
| Live Linux namespaces | Ubuntu 24.04 | `LinuxNamespaceBackend` in a delegated systemd scope: namespaces, cgroup v2 limits, seccomp and Landlock |
| Live macOS Seatbelt | macOS 15 and 26, Apple silicon and Intel | `MacOSSeatbeltBackend`: filesystem, network, process and signal denials, executable checks, timeouts, graceful and forced termination, an orphaned workload, a crashed caller, workspace snapshots and the example |
| Live Windows | Windows Server 2025, Python 3.12 and 3.14 | `WindowsJobBackend`, the ACL grants, and every `WindowsAppContainerBackend` case, including the check for leftover AppContainer profiles |

The SSH job covers the default Podman profile. Checkpoints, resource limits, S3 and
the remote service (`RemoteServer`, leases and reconciliation after the server
process is killed) run in the main Podman job.

## Packaging and documentation

| Job | What runs |
| --- | --- |
| Lint | Ruff, the Ruff formatter, and Pyrefly for Linux, Windows and macOS, plus repository checks |
| Lowest dependencies | The full suite on Python 3.12 with the lowest supported version of each dependency |
| Package | Builds the sdist and wheel, runs `twine check --strict`, and smoke-tests the wheel with and without the S3 extra |
| Documentation | A strict Zensical build, a link check and a diagram check |
| Markdown | `markdownlint-cli2` |
| Coverage | Combines branch coverage from the core and live jobs |

## Verified locally

Maintainers also run the live suites on Windows 11 with Podman Desktop (a Podman
machine reached over SSH, rootless and rootful), Podman's Docker-compatible API,
a kind cluster and WSL 2 with a delegated systemd scope.

## Not covered

- **Container backends on macOS.** Hosted macOS runners can't start a Podman machine
  because they don't support nested virtualization; the container backends are
  tested on Linux, where they enforce the same boundary.
- **Restricted low-integrity tokens on hosted Windows.** Hosted runners either
  disable User Account Control or can't initialize a low-integrity process. The
  backend reports the token as unavailable and refuses the policy; it doesn't fall
  back.
- **An independent security review.** The CI evidence above is the maintainers'
  own; no third party has reviewed Isolattice.

## Version and privilege matrix

<!-- compatibility-matrix:start -->

Generated from the CI workflow by `scripts/compatibility_matrix.py`; `scripts/validate_repository.py` fails when it is out of date. One push runs 93 jobs.

| Job | Runs | Runners | Targets | Python | Privilege | Evidence |
| --- | --- | --- | --- | --- | --- | --- |
| Lint, type check and repository invariants (`lint`) | 1 | ubuntu-latest | - | 3.14 | Runner user | Ruff, the Ruff formatter, Pyrefly for Linux, Windows and macOS, repository validation and this matrix |
| Test (`test`) | 52 | ubuntu-22.04, ubuntu-24.04, ubuntu-26.04, ubuntu-22.04-arm, ubuntu-24.04-arm, ubuntu-26.04-arm, windows-2022, windows-2025, windows-11-arm, macos-15, macos-26, macos-15-intel, macos-26-intel | - | 3.12, 3.13, 3.14, 3.15 | Runner user; hosted Windows accounts are administrators | Unit, property-based, contract and skill tests; Windows Job Object and AppContainer tests on Windows images |
| Test with the lowest supported dependencies (`lowest`) | 1 | ubuntu-latest | - | 3.12 | Runner user | The full suite with the lowest direct dependencies |
| Build and smoke-test the package (`package`) | 1 | ubuntu-latest | - | 3.14 | Runner user | sdist and wheel build, `twine check --strict`, the core wheel without extras and with the S3 extra |
| Documentation (`docs`) | 1 | ubuntu-latest | - | 3.14 | Runner user | Strict Zensical build, link check and diagram check |
| Markdown lint (`markdown`) | 1 | ubuntu-latest | - | - | Runner user | `markdownlint-cli2` |
| Test (`distro`) | 20 | ubuntu-24.04 | debian:stable, fedora:latest, almalinux:latest, rockylinux/rockylinux:latest, amazonlinux:latest, opensuse/leap:latest, opensuse/tumbleweed:latest, archlinux:latest, alpine:latest, voidlinux/voidlinux-musl:latest | 3.12, 3.14 | Unprivileged user in the distribution container | The core suite on each distribution's libc and file system |
| Test (`bsd`) | 3 | ubuntu-24.04 | FreeBSD, OpenBSD, NetBSD | python3.12, python3 | root in a BSD virtual machine | The core suite against the built wheel |
| Live Podman (rootless, rootful runc with CRIU) and S3 (`live-podman`) | 2 | ubuntu-latest | - | 3.12, 3.14 | Rootless engine as the runner user; rootful engine (runc, CRIU) and a root client for checkpoints | Podman backend, resource limits, pod budgets, checkpoints, snapshots, the remote service, S3 and every Podman example |
| Live Podman over SSH (remote engine) (`live-podman-ssh`) | 1 | ubuntu-latest | - | 3.14 | Rootless engine reached over `ssh://` with a dedicated key | The rootless Podman suite and examples through a remote connection |
| Live Docker Engine (`live-docker`) | 1 | ubuntu-latest | - | 3.12 | Rootful Docker Engine through the runner's socket | Docker backend, workspaces and snapshots |
| Live Kubernetes (kind) (`live-kubernetes`) | 1 | ubuntu-latest | - | 3.12 | Cluster admin for setup; tests use a least-privilege operator ServiceAccount | Kubernetes Pods and Jobs, RBAC, NetworkPolicy, multi-node scheduling and orphan recovery on kind |
| Live Linux namespaces in a delegated cgroup (`live-linux`) | 1 | ubuntu-24.04 | - | 3.12 | Unprivileged user in a delegated systemd scope | Linux namespaces, cgroup v2 limits, seccomp and Landlock |
| Live macOS Seatbelt (`live-macos`) | 4 | macos-15, macos-26, macos-15-intel, macos-26-intel | - | 3.12 | Runner user | macOS Seatbelt backend and its example |
| Live Windows Job Object and AppContainer (`live-windows`) | 2 | windows-latest | - | 3.12, 3.14 | Administrator runner account; workloads in Job Objects and AppContainers | Windows Job Object, restricted token and AppContainer backends and examples |
| Combined coverage (`coverage`) | 1 | ubuntu-latest | - | 3.14 | Runner user | Combined branch coverage gate across every job |

<!-- compatibility-matrix:end -->

## Related

- [Testing](../development/testing.md)
- [Platform limitations](../security/platform-limitations.md)
- [Capabilities](capabilities.md)
