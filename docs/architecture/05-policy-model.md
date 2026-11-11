# 05. Policy model

## Policy

`SandboxPolicy` states what an instance must enforce. Backends either enforce each
setting or reject the policy in `prepare()` with `SandboxCapabilityError`; nothing is
downgraded silently.

![Policy enforcement: validate, check the backend, prepare and verify, or fail closed](../assets/diagrams/policy-enforcement-flow.png)

| Field | Default | Meaning |
| --- | --- | --- |
| `network` | `NONE` | `NONE`, `ENABLED` or `ALLOWLIST` |
| `egress_allowlist` | `()` | Nonempty tuple of canonical CIDR, protocol and port rules exactly when `network=ALLOWLIST` |
| `read_only_root` | `True` | Read-only root filesystem |
| `memory_bytes`, `cpu_cores`, `process_limit` | `None` | Per-execution limits |
| `instance_budget` | `None` | A `ResourceBudget` shared by all executions of the instance |
| `scratch_bytes` | `None` | Size of the writable scratch area |
| `scratch_inodes` | `None` | Inode cap for the scratch area; requires `scratch_bytes` |
| `workspace` | `False` | Persistent workspace shared by executions; enables workspace snapshots |
| `workspace_bytes` | `None` | Workspace size cap; requires `workspace`; enforced by Podman as a tmpfs volume |
| `mounts` | `()` | Up to 16 `BindMount` host paths; read-only, `nosuid`, `nodev` and `noexec` unless stated; adds `BIND_MOUNTS` to `required_capabilities` |
| `egress_proxy` | `None` | `http://IP:PORT` or `socks5://IP:PORT` exported as proxy variables; needs `ALLOWLIST` and a rule permitting the proxy |
| `required_capabilities` | `()` | Capabilities that must be `SUPPORTED`, or the instance is not created |
| `execution_timeout` | `30.0` | Default deadline per execution, overridable per request |
| `startup_timeout` | `120.0` | Boundary allocation and verified backend start; execution time begins afterwards |
| `max_concurrent_executions` | `4` | Admission limit per instance |
| `output_queue_chunks` | `16` | Streaming queue depth for `output()` |
| `stdout_limit`, `stderr_limit` | `1048576` | Capture bounds in bytes |
| `termination` | `TerminationPolicy()` | Cleanup timing; see the [termination engine](11-termination-engine.md) |

## Acknowledgements

Some backends cannot enforce a default. Rather than weaken it, they require the
policy to state the weaker setting explicitly:

- Windows Job Object requires `network=ENABLED`. Kubernetes requires it unless
  `network_probe_image` is configured; with that image, owned NetworkPolicies and
  an in-Pod startup probe enforce `NONE` or `ALLOWLIST`. Podman accepts `NONE` and
  `ENABLED`; Linux, AppContainer and Docker accept only `network=NONE`.
- Windows Job Object requires `read_only_root=False`; AppContainer requires
  `read_only_root=True`; Docker and Kubernetes reject a writable root.
- Backends that cannot provide a workspace, scratch limit or instance budget reject
  those settings. The [capabilities reference](../reference/capabilities.md) lists
  each combination.

## Required capabilities

A capability listed in `required_capabilities` must be reported as `SUPPORTED`. The
single exception is Podman, which accepts `CHECKPOINTS` at `LIMITED` and then runs a
live CRIU probe before the instance is returned. Required checks run in `prepare()`
against the live environment, not against cached discovery output.

## Validation

Invalid values raise `TypeError` or `ValueError` on construction: wrong types,
non-positive or non-finite limits and timeouts, a `ResourceBudget` without any
limit, or non-`Capability` entries. Requiring `INSTANCE_LIMITS`, `DISK_LIMIT`,
`WORKSPACE` or `SNAPSHOTS` without the matching policy setting (`instance_budget`,
`scratch_bytes` or `workspace_bytes`, `workspace`, or a workspace or writable root) is a `ValueError`, as
is `scratch_inodes` without `scratch_bytes` or `workspace_bytes` without `workspace`.
Requiring `BIND_MOUNTS` without `mounts` is a `ValueError`. Mount targets must be
normalized absolute paths, must not nest, and must avoid `/`, `/proc`, `/sys`,
`/dev`, `/tmp`, `/run` and `/workspace`. An `egress_proxy` must use a literal IP
address, and `egress_allowlist` must permit TCP to that address and port.
Policies are immutable; a different policy needs a new instance.

See the [policy reference](../reference/policies.md).
