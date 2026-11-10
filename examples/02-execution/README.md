---
category: 2
status: runnable
---

# 02 Execution

Shows how an `ExecutionRequest` reaches the workload and how output is captured and
bounded.

| Script | What it shows | Engine |
| --- | --- | --- |
| [`podman_io.py`](https://github.com/smuniharish/isolattice/blob/main/examples/02-execution/podman_io.py) | stdin, explicit environment, `cwd`, two concurrent executions, stdout/stderr limits and truncation | Rootless Podman |
| [`podman_scripts.py`](https://github.com/smuniharish/isolattice/blob/main/examples/02-execution/podman_scripts.py) | `ExecutionRequest.shell` with positional arguments, and `inherit_environment` forwarding one allowlisted host variable | Rootless Podman |

The `podman_io.py` policy sets `execution_timeout=60`, `stdout_limit=8` and `stderr_limit=4`, and
runs two requests concurrently with `asyncio.gather` on one instance.

## Prerequisites

- Python 3.12+ and a synced checkout (`uv sync`).
- An explicit **rootless** Podman connection.
- An already-local image containing `/bin/sh` (for example
  `docker.io/library/alpine:3.22`, pulled with `podman --connection NAME pull`).

## Run

```shell
uv run python examples/02-execution/podman_io.py --connection podman-machine-default --image docker.io/library/alpine:3.22
uv run python examples/02-execution/podman_scripts.py --connection podman-machine-default --image docker.io/library/alpine:3.22
```

## Expected output

`podman_io.py`:

```text
stdin/environment/cwd: verified
Bounded capture: abcdefgh
Concurrent boundaries: distinct
Owned container released: True
```

`podman_scripts.py`:

```text
Script output: args=two words|$(touch /tmp/pwned) mode=demo
Arguments passed without shell re-parsing: True
Non-allowlisted host variable forwarded: False
```

## Acceptance

`podman_io.py` raises `RuntimeError` unless:

- the first request reads `payload` from stdin, sees `GREETING=hello` and runs in
  `/tmp`, then writes `received` to stdout and `warn` to stderr with exit code 0;
- the second request prints 16 bytes, stdout is truncated to `abcdefgh` and
  `stdout_truncated` is `True`;
- the two executions report different `termination.boundary_id` values;
- both report `termination.resources_released`.

`podman_scripts.py` exits with a non-zero code inside the container, and the script
raises `RuntimeError`, unless the shell receives exactly two positional arguments
unchanged, `$(touch /tmp/pwned)` is never evaluated, `APP_MODE=demo` is present and
`HOST_SECRET` (present in the source mapping but not allowlisted) is absent.

The live suite
[`tests/integration/test_podman_backend.py`](https://github.com/smuniharish/isolattice/blob/main/tests/integration/test_podman_backend.py)
runs the script as a separate process and checks these lines.

## Cleanup

Every execution has its own container, which is verified terminated and removed before
its result is returned. Closing the instance and sandbox releases everything else they
own.

## Security

- Containers share the host kernel; kernel or engine exploits are out of scope.
- The workload receives only the variables in `ExecutionRequest.environment`; the host
  and image environments are not inherited, and `PATH` is unset.
- Arguments are passed as an argv tuple. Do not build shell strings from untrusted input;
  `ExecutionRequest.shell` passes extra arguments as positional parameters (`"$1"`)
  so the shell never re-parses them.
- `inherit_environment` copies only named variables and raises when a required one is
  missing; there are no wildcards.
- Workload output is sensitive data. Output limits keep captured memory bounded;
  bytes beyond the limit are discarded and flagged.

See the [execution model](https://isolattice.readthedocs.io/en/latest/concepts/execution-model/)
and [policy reference](https://isolattice.readthedocs.io/en/latest/reference/policies/).
