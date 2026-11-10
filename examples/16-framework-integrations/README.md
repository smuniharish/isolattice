---
category: 16
status: runnable
---

# 16 Framework integrations

The FastAPI example owns a `Sandbox` and `SandboxInstance` in the ASGI lifespan,
injects the backend, and runs a fixed command from an in-process request. No
framework-specific adapter is added to the core.

| Script | What it shows | Engine |
| --- | --- | --- |
| [`podman_fastapi.py`](https://github.com/smuniharish/isolattice/blob/main/examples/16-framework-integrations/podman_fastapi.py) | Backend injection, FastAPI lifespan ownership, request handling and verified cleanup | Rootless Podman |

## Prerequisites

- Python 3.12+ and `uv sync --extra fastapi`.
- An explicit rootless Podman connection and a local image containing `/bin/sh`.

## Run

```shell
uv run --extra fastapi python examples/16-framework-integrations/podman_fastapi.py --connection podman-machine-default --image docker.io/library/alpine:3.22
```

## Expected output

```text
FastAPI status: 200
Sandbox output: fastapi-lifespan
Termination: terminated
Lifespan cleanup: completed
```

## Acceptance

- A request runs the fixed command through the injected Podman backend.
- The result reports verified termination and resource release.
- Exiting the TestClient lifespan closes the owned instance and sandbox.
- [`tests/integration/test_podman_backend.py`](https://github.com/smuniharish/isolattice/blob/main/tests/integration/test_podman_backend.py) runs the script against a real engine.

## Cleanup

The ASGI lifespan owns the `Sandbox` and `SandboxInstance` with async context
managers. Their exit paths clean up the owned boundary.

## Security

- The example is an in-process integration test, not a network-facing service.
- The route accepts no command, source code, environment or other workload input.
- Code produced by an LLM is untrusted. Built-in backends share the host (or node)
  kernel, so kernel, engine, runtime or cluster exploits are out of scope, and the
  Windows Job Object backend is not a security boundary.
- Do not expose code execution without authentication, authorization, request limits
  and a backend qualified for the intended threat model. Never pass host credentials
  to workloads.

See the [public API specification](https://isolattice.readthedocs.io/en/latest/architecture/03-public-api-specification/) and [FastAPI lifespan documentation](https://fastapi.tiangolo.com/advanced/events/).
