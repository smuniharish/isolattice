---
category: 3
status: runnable
---

# 03 Security

Shows bind mounts and opt-in networking on rootless Podman, with every control
observed from inside the workload.

| Script | Security behavior it checks | Engine |
| --- | --- | --- |
| [`podman_mounts_network.py`](https://github.com/smuniharish/isolattice/blob/main/examples/03-security/podman_mounts_network.py) | Read-only host mount denies writes; an explicit writable mount reaches the host; `NetworkAccess.ENABLED` has a default route while the default policy has none | Rootless Podman |

The other security probes live with the backend that enforces them, because each
backend enforces different controls:

| Script | Security behavior it checks |
| --- | --- |
| [`08-native-backends/linux_namespaces.py`](https://github.com/smuniharish/isolattice/blob/main/examples/08-native-backends/linux_namespaces.py) | uid 65534, no capabilities, `no_new_privs`, seccomp, hidden home, read-only root, blocked network |
| [`08-native-backends/windows_appcontainer.py`](https://github.com/smuniharish/isolattice/blob/main/examples/08-native-backends/windows_appcontainer.py) | Denied user profile, registry writes and network; no host environment |
| [`08-native-backends/windows_restricted_token.py`](https://github.com/smuniharish/isolattice/blob/main/examples/08-native-backends/windows_restricted_token.py) | Low integrity level; denied writes and parent-process termination access |
| [`09-container-integrations/docker_isolated_run.py`](https://github.com/smuniharish/isolattice/blob/main/examples/09-container-integrations/docker_isolated_run.py) | uid 65534, zero capabilities, read-only root |
| [`10-kubernetes/kubernetes_isolated_run.py`](https://github.com/smuniharish/isolattice/blob/main/examples/10-kubernetes/kubernetes_isolated_run.py) | uid 65534, zero capabilities, read-only root, no service-account token |
| [`18-failure-scenarios/podman_failures.py`](https://github.com/smuniharish/isolattice/blob/main/examples/18-failure-scenarios/podman_failures.py) | Unsupported network policy rejected before allocation |

Each script observes the denial from inside the workload; a policy object alone is not
evidence.

## Prerequisites

- Python 3.12+ and a synced checkout (`uv sync`).
- For `podman_mounts_network.py`: an explicit **rootless** Podman connection and an
  already-local image containing `/bin/sh` and `/sbin/ip` (Alpine has both).

For the other scripts, the prerequisites of the backend you run: see [08](../08-native-backends/README.md),
[09](../09-container-integrations/README.md), [10](../10-kubernetes/README.md) and
[18](../18-failure-scenarios/README.md).

## Run

```shell
uv run python examples/03-security/podman_mounts_network.py --connection podman-machine-default --image docker.io/library/alpine:3.22
```

## Expected output

```text
report input
Read-only mount: write denied
Output mount: written
Network: default route present
Host file unchanged: True
Size written to host: 13
Default policy routes: none
```

## Acceptance

A security example in this repository must:

- print the backend's capability evidence (`SUPPORTED`, `LIMITED` or `UNSUPPORTED`);
- show that an allowed operation works and that a denied operation actually fails
  inside the workload;
- show that a policy requiring an unavailable capability raises
  `SandboxCapabilityError` instead of running with weaker isolation.

`podman_mounts_network.py` must print every line above; the script raises
`RuntimeError` if the run fails or its container is not released, and
[`tests/integration/test_podman_backend.py`](https://github.com/smuniharish/isolattice/blob/main/tests/integration/test_podman_backend.py)
runs it and checks the output.

Network behavior differs by backend: Podman accepts `NetworkAccess.NONE` (the
default) and `NetworkAccess.ENABLED`; Docker, Linux and AppContainer require
`network=NetworkAccess.NONE`; Windows Job requires `NetworkAccess.ENABLED`.
Kubernetes requires `NetworkAccess.ENABLED` unless it is configured with
`network_probe_image`, which adds verified NetworkPolicy enforcement for `NONE` and
`ALLOWLIST` (see the [Kubernetes example](../10-kubernetes/README.md)). No other
backend supports `NetworkAccess.ALLOWLIST`.

## Cleanup

Every probe ends with verified termination of its boundary
(`termination.resources_released`). Negative probes use only benign operations.
`podman_mounts_network.py` deletes its temporary host directories when it exits.

## Security

- Shared-kernel backends (containers, Pods, namespaces, AppContainers) exclude
  kernel, engine, runtime or cluster exploits from their threat model.
- Missing privileges or skipped tests are never counted as passed enforcement.
- Platform limitations are part of the expected output, not errors to hide.
- `NetworkAccess.ENABLED` gives the workload unrestricted outbound access, including
  services reachable from the engine host. No ports are published.
- A writable mount lets the workload change host files. Mount sources are resolved
  once before the container is created; keep them in directories that untrusted
  users cannot replace.

See the [security model](https://isolattice.readthedocs.io/en/latest/concepts/security-model/),
[guarantees](https://isolattice.readthedocs.io/en/latest/security/guarantees/) and
[platform limitations](https://isolattice.readthedocs.io/en/latest/security/platform-limitations/).
