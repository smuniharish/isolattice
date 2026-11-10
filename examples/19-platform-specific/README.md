---
category: 19
status: runnable
---

# 19 Platform specific

[`platform_report.py`](https://github.com/smuniharish/isolattice/blob/main/examples/19-platform-specific/platform_report.py)
probes every native backend that can be configured on the current host and prints
its own evidence: availability, the probe error, each capability state with its
detail, and the stated limitations. `--require NAME` exits with status 1 unless that
backend reports itself available, so a deployment can gate on discovered evidence
rather than on `sys.platform`. The CI
[version and privilege matrix](https://isolattice.readthedocs.io/en/latest/reference/tested-platforms/#version-and-privilege-matrix)
lists where each backend is exercised.

The platform-specific backend examples live with their backend:

| Platform | Backend | Scripts |
| --- | --- | --- |
| Linux | `LinuxNamespaceBackend` | [08 `linux_namespaces.py`](../08-native-backends/README.md) |
| Windows | `WindowsJobBackend` | [04 `windows_job_limits.py`](../04-resource-management/README.md), [07 `windows_job_capabilities.py`](../07-capabilities-and-backends/README.md), [08 `windows_restricted_token.py`](../08-native-backends/README.md) |
| Windows | `WindowsAppContainerBackend` | [08 `windows_appcontainer.py`](../08-native-backends/README.md) |
| Any host with Podman | `PodmanBackend` | [01](../01-getting-started/README.md), [02](../02-execution/README.md), [04](../04-resource-management/README.md), [06](../06-async-and-cancellation/README.md), [07](../07-capabilities-and-backends/README.md), [12](../12-snapshots/README.md), [13](../13-checkpoints/README.md), [18](../18-failure-scenarios/README.md) |
| macOS | `MacOSSeatbeltBackend` | [08 `macos_seatbelt.py`](../08-native-backends/README.md) |

## Prerequisites

- Linux: unprivileged user namespaces, Landlock, libseccomp and a delegated cgroup v2
  subtree, for example through
  [`scripts/linux/isolattice-delegated-run.sh`](https://github.com/smuniharish/isolattice/blob/main/scripts/linux/isolattice-delegated-run.sh).
  Live-tested in WSL2.
- Windows: Windows 10 1703 or later for AppContainer, with a Python installed under
  Program Files for AppContainer workloads.
- Podman on Windows or macOS runs inside a Podman machine VM; resource limits need
  delegated cgroup controllers on the connection, and checkpoints and instance
  budgets need its rootful connection.

## Run

```shell
uv run python examples/19-platform-specific/platform_report.py --require windows-job
uv run python examples/19-platform-specific/platform_report.py --require macos-seatbelt
uv run python examples/19-platform-specific/platform_report.py --cgroup-root "$ISOLATTICE_LINUX_CGROUP_ROOT" --require linux-namespaces
```

## Expected output

On Windows (the counts and details are the backend's own and are abbreviated here):

```text
Platform: win32
windows-job: available=True (4 supported, 3 limited, 11 unsupported)
  filesystem_isolation: unsupported - workloads keep the calling user's filesystem access
  ...
  limitation: Containment only, not a security boundary: workloads keep the caller's access.
  ...
windows-appcontainer: available=True (8 supported, 5 limited, 5 unsupported)
  ...
Required backends available: windows-job
```

Requiring a backend the host cannot provide prints
`required backend unavailable: NAME` on standard error and exits with status 1.
On Linux without `--cgroup-root` the backend is reported as not configured.

## Acceptance

Platform examples print the backend's own capability evidence and limitations, and
check native identity (cgroup, Job Object, AppContainer SID or container ID) rather
than inferring support from the OS name. Skipped tests are reported as skips, not
passes; each live CI job writes its executed count and every skip with its reason to
the job summary.

- [`tests/integration/test_windows_backend.py`](https://github.com/smuniharish/isolattice/blob/main/tests/integration/test_windows_backend.py),
  [`test_macos_backend.py`](https://github.com/smuniharish/isolattice/blob/main/tests/integration/test_macos_backend.py)
  and [`test_linux_backend.py`](https://github.com/smuniharish/isolattice/blob/main/tests/integration/test_linux_backend.py)
  run `platform_report.py` live and check both the passing and the refused gate.

## Cleanup

`platform_report.py` only probes; it creates no instance and removes its temporary
working directory.

Each platform verifies that its own boundary is empty and released: cgroup
`populated 0` on Linux, Job Object accounting on Windows, and engine state plus
container removal for Podman.

## Security

- No backend is certified for hostile multi-tenant use.
- No platform is assumed to be equivalent to Linux. The Windows Job Object backend is
  not a security boundary, and shared-kernel backends remain exposed to kernel
  vulnerabilities.

See [platform limitations](https://isolattice.readthedocs.io/en/latest/security/platform-limitations/)
and the [testing guide](https://isolattice.readthedocs.io/en/latest/development/testing/).
