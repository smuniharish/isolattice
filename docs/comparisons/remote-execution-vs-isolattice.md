# Remote execution versus Isolattice

Remote execution covers anything that runs work on another machine: SSH, task queues
such as Celery, hosted code-execution sandboxes and cloud batch services.

!!! note "Remote engines and the remote service"
    Podman, Docker and Kubernetes backends can drive an engine or cluster on another
    host; CI tests Podman over `ssh://`. The optional `isolattice[remote]` service runs
    any backend behind an authenticated server with leases and crash reconciliation.
    See the [remote](../backends/remote.md) page.

## When to use which

- **Use an existing remote system** when you need queues, retries or job
  distribution. Task queues, SSH and hosted sandboxes are the right choice for
  scaling and machine-level isolation.
- **Point a container backend at a remote engine** to run contained workloads on a
  bigger machine: a Podman `ssh://` connection, a remote Docker host or a kubeconfig
  context.
- **Run an Isolattice `RemoteServer`** next to the engine when clients may disappear
  or several hosts serve one pool: the server owns leases, cleanup and
  reconciliation.

## Comparison

| | Remote execution systems | Isolattice |
| --- | --- | --- |
| Runs work on another host | Yes | Through a remote engine, or a `RemoteServer` on that host |
| Scheduling, retries, queues | Usually | Capacity-based placement and idempotent creation; no job queue |
| Per-command containment | Depends on the system | Yes, per backend and policy |
| Verified process-tree cleanup | Rarely exposed | Yes |
| Remote leases and orphan reconciliation | System-specific | Server-side leases and journal-driven reconciliation |

A custom `CommandRunner` can wrap engine client commands (for example to audit or
route them), but it does not make Isolattice a remote execution system. See
[custom integrations](../guides/custom-integrations.md).
