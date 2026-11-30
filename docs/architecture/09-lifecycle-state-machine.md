# 09. Lifecycle state machine

## Owners

| Owner | States | Transitions |
| --- | --- | --- |
| `Sandbox` | `open`, `closing`, `closed`, `failed` | `close()` or leaving the context closes every instance it created |
| `SandboxInstance` | `ready`, `stopping`, `closed`, `failed` | `stop()`, `kill()` or `close()` move from `ready` to `stopping` |
| `ExecutionHandle` | running, paused, cleaning up, finished | Ends with a verified termination report or an error |

Operations on an owner that is not in the required state raise `SandboxStateError`.

## Instance lifecycle

![Instance states from ready through stopping to closed or failed](../assets/diagrams/instance-lifecycle.png)

- `Sandbox.create()` returns an instance only after `prepare()` and any snapshot
  imports succeeded. Otherwise the session is closed and the instance never exists.
- In `ready`, the instance admits `start()`, `run()`, `snapshot()` and `restore()`.
  `start()` raises
  `SandboxStateError` when `max_concurrent_executions` executions are active.
- `stop()`, `kill()` and `close()` coordinate shutdown of all active executions.
  `kill()` requests forced termination rather than a graceful stop.
- The instance becomes `closed` when every boundary was verified and released and
  the session closed. Otherwise it becomes `failed` and the caller receives a
  `BaseExceptionGroup` of every cleanup failure; a `SANDBOX_CLEANUP_FAILED` event is
  emitted.
- If late cleanups are still pending after their deadline, the session and its
  instance-wide resources are retained instead of being released over a live
  boundary, and the stop reports a `TerminationVerificationError`.

## Execution lifecycle

![Execution from boundary creation to verified release](../assets/diagrams/execution-lifecycle.png)

An execution runs in its own boundary and can stream bounded output through
`output()`. Completion, failure, timeout, cancellation and stop all require
cleanup. The result reports the workload exit code and verified termination;
cleanup that cannot be verified is reported as an error.

`policy.startup_timeout` bounds allocation and backend start. Once
`start_boundary` returns, the execution deadline is `request.timeout`, or
`policy.execution_timeout` when unset. On either expiry the boundary is terminated
and `SandboxTimeoutError` carries the report.
`cancel(force=False)` terminates only that execution and returns its report.

## Pause and resume

`pause()` moves a running execution to paused through the session's
`pause_boundary`, and `resume()` returns it to running through `resume_boundary`.
Both hold the execution's artifact lock, so they never interleave with a checkpoint
or container snapshot, which refuse a paused execution. A failed pause leaves the
execution running; a failed resume leaves it paused so it can be retried.
The deadline keeps counting while paused. Termination of a paused boundary resumes
it first, because engines refuse to stop paused containers and frozen tasks cannot
handle a graceful signal; a failed resume is kept as a report note, or grouped with
the termination error.

## Pools and supervision

`SandboxPool` owns `size` instances and leases each to one execution at a time. A
pool moves through `new`, `opening`, `open`, `closing` and `closed`, or `failed`
when it can no longer replace a retired instance. An instance is returned to the
pool only when it is `ready` with no cleanup failure, unobserved execution or
pending late cleanup; otherwise the pool closes it, records any failure for
`close()` and creates a replacement.

`run_supervised()` treats an attempt as restartable only when its termination
report is `terminated` with resources released, the exit code (or timeout) matches
the `RestartPolicy`, and the restart budget remains. It emits
`execution.restarting` before the back-off delay, which it waits outside any pool
lease. Uncertain termination and cleanup failures are raised immediately.

## Cleanup deadline

`TerminationPolicy.cleanup_deadline` starts when cleanup begins. When it expires,
the runtime emits `TERMINATION_UNKNOWN`, keeps the cleanup task running as an owned
late cleanup, and raises `TerminationVerificationError` with state `unknown`. The
late cleanup later emits `LATE_CLEANUP_FINISHED` or `LATE_CLEANUP_FAILED`, and
`SandboxInstance.pending_late_cleanups` counts the outstanding ones.

## Cancellation

Cleanup runs in owned tasks. Cancelling a waiter does not cancel cleanup: the waiter
waits for cleanup to finish or its deadline to pass, then re-raises the cancellation
together with any cleanup failure. Each `Sandbox` belongs to one event loop.
