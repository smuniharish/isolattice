# Getting started

Choose a backend for your environment. Isolattice refuses to create the sandbox
if that backend cannot enforce a required capability.

1. [Installation](installation.md): install the package and check your backend's
   prerequisites.
2. [Quickstart](quickstart.md): run a command, stream its output, and see how
   timeouts and cancellation work.

| You have | Use |
| --- | --- |
| Podman or Podman Desktop | [Podman](../backends/podman.md) |
| A Docker Engine API endpoint | [Docker API](../backends/docker.md) |
| A Kubernetes cluster | [Kubernetes](../backends/kubernetes.md) |
| Linux with a delegated cgroup v2 subtree | [Linux namespaces](../backends/linux.md) |
| macOS with Seatbelt | [macOS](../backends/macos.md) |
| Windows 10 or 11 | [Windows](../backends/windows.md) |
| A trusted Isolattice server | [Remote](../backends/remote.md) |

!!! warning "Before you run anything important"

    Built-in backends share the host or node kernel, and the Windows Job Object
    backend is not a security boundary; none defends against kernel exploits.
    Read the [threat model](../security/threat-model.md) and
    [platform limitations](../security/platform-limitations.md).
