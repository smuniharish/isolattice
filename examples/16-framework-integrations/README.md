---
category: 16
status: runnable
---

# 16 Framework integrations

These examples embed Isolattice in common application shapes. Each one injects
the backend, owns its `Sandbox` and instances with async context managers and
checks verified termination; none adds a framework-specific adapter to the core.

| Script | What it shows | Engine |
| --- | --- | --- |
| [`podman_fastapi.py`](https://github.com/smuniharish/isolattice/blob/main/examples/16-framework-integrations/podman_fastapi.py) | FastAPI lifespan ownership, backend injection and a fixed command per request | Rootless Podman |
| [`podman_starlette.py`](https://github.com/smuniharish/isolattice/blob/main/examples/16-framework-integrations/podman_starlette.py) | Starlette lifespan, allow-listed Python jobs, a concurrency cap and 404 for unknown jobs | Rootless Podman |
| [`podman_asyncio_service.py`](https://github.com/smuniharish/isolattice/blob/main/examples/16-framework-integrations/podman_asyncio_service.py) | A plain `asyncio.start_server` service with idle timeouts, line limits and concurrent clients | Rootless Podman |
| [`podman_jupyter.py`](https://github.com/smuniharish/isolattice/blob/main/examples/16-framework-integrations/podman_jupyter.py) with [`isolattice_notebook.ipynb`](https://github.com/smuniharish/isolattice/blob/main/examples/16-framework-integrations/isolattice_notebook.ipynb) | A notebook using top-level `await`, executed by `nbclient` in a real `ipykernel`; a runaway cell is terminated | Rootless Podman |
| [`podman_ml_training.py`](https://github.com/smuniharish/isolattice/blob/main/examples/16-framework-integrations/podman_ml_training.py) | Model training with no network and memory and process limits; weights exported from the owned workspace | Rootless Podman |
| [`podman_data_processing.py`](https://github.com/smuniharish/isolattice/blob/main/examples/16-framework-integrations/podman_data_processing.py) | CSV aggregation over a read-only input mount and a writable output mount | Rootless Podman |
| [`podman_llm_code.py`](https://github.com/smuniharish/isolattice/blob/main/examples/16-framework-integrations/podman_llm_code.py) | Generated code under a deny-by-default policy: secret, network, root-filesystem and infinite-loop attempts are contained | Rootless Podman |
| [`podman_background_workers.py`](https://github.com/smuniharish/isolattice/blob/main/examples/16-framework-integrations/podman_background_workers.py) | Queue workers sharing a bounded `SandboxPool`; a crashing job is recorded, not fatal | Rootless Podman |

## Prerequisites

- Python 3.12+ and `uv sync --extra fastapi` (FastAPI and Starlette); the Jupyter
  runner needs the `test` dependency group (`nbclient`, `nbformat`, `ipykernel`).
- An explicit rootless Podman connection.
- `podman_fastapi.py` needs a local image containing `/bin/sh`; every other script
  runs Python inside the container and needs a local Python image, for example
  `docker.io/library/python:3.13-alpine`. Containers start without a `PATH`, so the
  scripts pass the absolute interpreter `--python /usr/local/bin/python3` (the
  default for the official images).

## Run

```shell
uv run --extra fastapi python examples/16-framework-integrations/podman_fastapi.py --connection podman-machine-default --image docker.io/library/alpine:3.22
uv run --extra fastapi python examples/16-framework-integrations/podman_starlette.py --connection podman-machine-default --image docker.io/library/python:3.13-alpine
uv run python examples/16-framework-integrations/podman_asyncio_service.py --connection podman-machine-default --image docker.io/library/python:3.13-alpine
uv run python examples/16-framework-integrations/podman_jupyter.py --connection podman-machine-default --image docker.io/library/python:3.13-alpine
uv run python examples/16-framework-integrations/podman_ml_training.py --connection podman-machine-default --image docker.io/library/python:3.13-alpine
uv run python examples/16-framework-integrations/podman_data_processing.py --connection podman-machine-default --image docker.io/library/python:3.13-alpine
uv run python examples/16-framework-integrations/podman_llm_code.py --connection podman-machine-default --image docker.io/library/python:3.13-alpine
uv run python examples/16-framework-integrations/podman_background_workers.py --connection podman-machine-default --image docker.io/library/python:3.13-alpine
```

To use the notebook interactively, open `isolattice_notebook.ipynb` in JupyterLab
or VS Code and set `CONNECTION`, `IMAGE` and `PYTHON` in its parameters cell.

## Expected output

`podman_fastapi.py`:

```text
FastAPI status: 200
Sandbox output: fastapi-lifespan
Termination: terminated
Lifespan cleanup: completed
```

`podman_starlette.py`:

```text
Primes below 5000: 669
Fibonacci(90): 2880067194370816120
Unknown job: 404
Lifespan cleanup: completed
```

`podman_asyncio_service.py`:

```text
Concurrent clients served: 3
square 12 -> 144
reverse isolattice -> ecittalosi
Unknown job: refused
Server closed before sandbox cleanup: True
```

`podman_jupyter.py`:

```text
Mean: 2.94
Stdev: 0.336
Released: True
Runaway cell terminated: True
Sandbox closed
```

`podman_ml_training.py`:

```text
Training: trained
Model parameters: 3
Held-out accuracy above 95%: True
```

`podman_data_processing.py`:

```text
Input write: denied
Rows processed: 6
Revenue east: 82.47
Revenue north: 29.99
Revenue south: 22.50
Host input unchanged: True
```

`podman_llm_code.py`:

```text
answer: 385
steal-secret: absent
exfiltrate: blocked
overwrite-system: read-only
infinite-loop: timed out and terminated
```

`podman_background_workers.py`:

```text
Jobs processed: 8
Failed jobs: [4]
Outputs: 0, 10, 20, 30, failed, 50, 60, 70
Pool released after workers stopped: True
```

## Acceptance

- Every request or job runs through the injected Podman backend and reports
  verified termination and resource release; each script raises on any deviation.
- Leaving the framework's lifespan, server, notebook or worker scope closes the owned
  instances and sandbox; the asyncio service stops accepting connections first.
- The Jupyter runner fails on any cell error and shuts down the kernel it started.
- The LLM example proves the host environment is not inherited, egress is blocked,
  the root filesystem is read-only and a timed-out loop is terminated and released.
- [`tests/integration/test_podman_backend.py`](https://github.com/smuniharish/isolattice/blob/main/tests/integration/test_podman_backend.py)
  runs every script against a real engine (`ISOLATTICE_TEST_PODMAN_PYTHON_IMAGE`
  selects the Python image); CI runs them over a local socket and over SSH.

## Cleanup

Each script owns its `Sandbox`, instances, pool, server or kernel with context
managers or `try`/`finally`. The data-processing script deletes its temporary
input and output directories.

## Security

- The examples are in-process demonstrations, not network-facing services; the
  asyncio service binds to `127.0.0.1` only.
- Requests select allow-listed jobs and pass validated arguments; they never carry
  source code, commands or environment variables.
- Code produced by an LLM is untrusted. Built-in backends share the host (or node)
  kernel, so kernel, engine, runtime or cluster exploits are out of scope, and the
  Windows Job Object backend is not a security boundary.
- Jupyter kernels on Windows can only use localhost TCP, which ipykernel reports as
  unencrypted; on Linux and macOS the runner uses IPC sockets. The notebook kernel is
  trusted host code; only the code it sends to the sandbox is contained.
- Do not expose code execution without authentication, authorization, request limits
  and a backend qualified for the intended threat model. Never pass host credentials
  to workloads.

See the [public API specification](https://isolattice.readthedocs.io/en/latest/architecture/03-public-api-specification/), [FastAPI lifespan documentation](https://fastapi.tiangolo.com/advanced/events/), [Starlette lifespan](https://www.starlette.io/lifespan/) and [nbclient](https://nbclient.readthedocs.io/).
