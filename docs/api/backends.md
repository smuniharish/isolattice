# Backends

Select a built-in backend by constructing it from its validated, immutable
configuration model, such as `PodmanBackend(PodmanBackendConfiguration(...))`, and
passing it to `SandboxConfiguration(backend=...)`. Container, namespace and AppContainer backends share
the host or node kernel; the Windows Job Object backend is not a security
boundary. See [Backends](../backends/linux.md) for the guarantees, host
requirements and limitations of each one.

::: isolattice.LinuxNamespaceBackend

::: isolattice.LinuxNamespaceBackendConfiguration

::: isolattice.MacOSSeatbeltBackend

::: isolattice.MacOSSeatbeltBackendConfiguration

::: isolattice.WindowsJobBackend

::: isolattice.WindowsJobBackendConfiguration

::: isolattice.WindowsAppContainerBackend

::: isolattice.WindowsAppContainerBackendConfiguration

::: isolattice.PodmanBackend

::: isolattice.PodmanBackendConfiguration

::: isolattice.DockerBackend

::: isolattice.DockerBackendConfiguration

::: isolattice.KubernetesBackend

::: isolattice.KubernetesBackendConfiguration
