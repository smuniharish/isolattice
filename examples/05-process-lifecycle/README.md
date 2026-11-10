---
category: 5
status: runnable
---

# 05 Process lifecycle

The lifecycle API is `SandboxInstance.start()`, `ExecutionHandle.wait()`,
`ExecutionHandle.pause()`, `ExecutionHandle.resume()`, `ExecutionHandle.cancel()`,
`SandboxInstance.stop()`, `SandboxInstance.kill()` and `close()`, all backed by
verified, identity-based termination.
`SandboxPool` and `run_supervised` build bounded pools and restart supervision on
top of it: an instance is reused, and a workload restarted, only after the previous
execution's termination was verified.

| Script | What it shows | Engine |
| --- | --- | --- |
| [`podman_pause_resume.py`](https://github.com/smuniharish/isolattice/blob/main/examples/05-process-lifecycle/podman_pause_resume.py) | A counting loop that makes no progress while paused, continues after `resume()`, and is cancelled while paused with verified container release | Rootless Podman on cgroup v2 |
| [`podman_pool_supervisor.py`](https://github.com/smuniharish/isolattice/blob/main/examples/05-process-lifecycle/podman_pool_supervisor.py) | `SandboxPool.map` over two instances with ordered results, and `run_supervised` restarting a workload that exits 75 twice, keeping its attempt counter in the owned workspace | Rootless Podman |

Process-tree termination is also demonstrated by these scripts:

| Script | Lifecycle behavior |
| --- | --- |
| [`04-resource-management/windows_job_limits.py`](https://github.com/smuniharish/isolattice/blob/main/examples/04-resource-management/windows_job_limits.py) | Timed-out child and grandchild terminated through the Job Object |
| [`06-async-and-cancellation/podman_stream_cancel.py`](https://github.com/smuniharish/isolattice/blob/main/examples/06-async-and-cancellation/podman_stream_cancel.py) | `start()`, streamed readiness, forced `cancel()` |
| [`08-native-backends/linux_namespaces.py`](https://github.com/smuniharish/isolattice/blob/main/examples/08-native-backends/linux_namespaces.py) | Background `sleep` tree cleaned up through the cgroup on timeout |
| [`08-native-backends/windows_restricted_token.py`](https://github.com/smuniharish/isolattice/blob/main/examples/08-native-backends/windows_restricted_token.py) | Descendant process verified exited after timeout |
| [`18-failure-scenarios/podman_failures.py`](https://github.com/smuniharish/isolattice/blob/main/examples/18-failure-scenarios/podman_failures.py) | Timeout with verified container release |

## Prerequisites

- Python 3.12+ and a synced checkout.
- An explicit rootless Podman connection on cgroup v2 (Podman machines qualify) and an
  already-local image containing `/bin/sh`. Discovery reports `PAUSE` unsupported on a
  rootless cgroup v1 engine, and `pause()` then raises `SandboxCapabilityError`.

## Run

```shell
uv run python examples/05-process-lifecycle/podman_pause_resume.py --connection podman-machine-default --image docker.io/library/alpine:3.22
uv run python examples/05-process-lifecycle/podman_pool_supervisor.py --connection podman-machine-default --image docker.io/library/alpine:3.22
```

## Expected output

```text
Paused: True
Output while paused: 0 lines
Resumed and progressing: True
Terminated while paused: terminated
Owned container released: True
Pause events recorded: True
Resume events recorded: True
```

`podman_pool_supervisor.py` prints:

```text
Pool size: 2
Results in request order: True
Every pooled execution released: True
Supervised output: succeeded on attempt 3
Restarts: 2
Failed exit codes: [75, 75]
Restart events recorded: 2
```

## Acceptance

- No output arrives during the 1.5 seconds the execution is paused, and new output
  arrives after `resume()`.
- Cancelling the paused execution resumes it, then reports `terminated` with the
  owned container released.
- `execution.paused` and `execution.resumed` events are emitted.
- Pooled results keep request order and every pooled container is released.
- Each restart is preceded by a verified termination and an `execution.restarting`
  event; the third attempt succeeds.

A further lifecycle example should show:

- graceful `stop()` followed by forced `kill()` on a workload that ignores the first
  signal, with the `TerminationPolicy` attempts and timeouts it used;
- children, grandchildren and background processes all gone afterwards, checked
  through the boundary (cgroup, Job Object or container), not by PID;
- `TerminationReport.state` and `resources_released` in every result;
- `TerminationVerificationError` when `cleanup_deadline` expires, with the state
  reported as unknown and the late cleanup reported by `LATE_CLEANUP_*` events.

## Cleanup

Success means the boundary is verified empty and its resources are released. A direct
child exiting is not enough. An unknown state is a failure, never a success.

## Security

- Shared-kernel backends exclude kernel or engine exploits; Windows Job Objects are
  not a security boundary.
- Identity is the boundary (container ID, cgroup, Job Object), never a reusable PID or
  a process group.

See [process management](https://isolattice.readthedocs.io/en/latest/guides/process-management/)
and [process-tree termination](https://isolattice.readthedocs.io/en/latest/guides/process-tree-termination/).
