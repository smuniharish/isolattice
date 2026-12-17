"""Train and evaluate a small model inside a network-less, memory-limited sandbox.

The training script is plain Python (logistic regression by gradient descent on a
deterministic synthetic dataset), so the example needs only a Python image. The
instance has no network, a memory limit and a process limit; the model's weights
are saved to the instance's owned workspace, exported as JSON by a second
execution in the same instance and evaluated on the host against held-out data.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import random

from isolattice import (
    ExecutionRequest,
    PodmanBackend,
    PodmanBackendConfiguration,
    PythonExecutionRequest,
    Sandbox,
    SandboxConfiguration,
    SandboxCreateRequest,
    SandboxPolicy,
)

TRAIN = """
import json, math, random
rng = random.Random(7)
def sample(n):
    rows = []
    for _ in range(n):
        x1, x2 = rng.uniform(-2, 2), rng.uniform(-2, 2)
        rows.append(((x1, x2), 1 if 1.5 * x1 - x2 + 0.25 > 0 else 0))
    return rows
w, b = [0.0, 0.0], 0.0
for epoch in range(300):
    for (x1, x2), y in sample(64):
        p = 1 / (1 + math.exp(-(w[0] * x1 + w[1] * x2 + b)))
        w[0] -= 0.1 * (p - y) * x1
        w[1] -= 0.1 * (p - y) * x2
        b -= 0.1 * (p - y)
json.dump({"weights": w, "bias": b}, open("/workspace/model.json", "w"))
print("trained")
"""

EXPORT = "print(open('/workspace/model.json').read())"


def accuracy(model: dict[str, list[float] | float]) -> float:
    weights = model["weights"]
    bias = model["bias"]
    if not isinstance(weights, list) or not isinstance(bias, float):
        raise TypeError("the exported model has an unexpected shape")
    # Deterministic held-out data, not a security use of randomness.
    rng = random.Random(1234)  # noqa: S311
    correct = 0
    for _ in range(2000):
        x1, x2 = rng.uniform(-2, 2), rng.uniform(-2, 2)
        label = 1 if 1.5 * x1 - x2 + 0.25 > 0 else 0
        score = 1 / (1 + math.exp(-(weights[0] * x1 + weights[1] * x2 + bias)))
        correct += (score > 0.5) == bool(label)
    return correct / 2000


async def main(connection: str, image: str, python: str) -> None:
    policy = SandboxPolicy(
        memory_bytes=256 * 1024 * 1024,
        process_limit=32,
        workspace=True,
        execution_timeout=120,
    )
    async with (
        Sandbox(
            SandboxConfiguration(
                backend=PodmanBackend(
                    PodmanBackendConfiguration(connection=connection, image=image)
                )
            )
        ) as sandbox,
        await sandbox.create(SandboxCreateRequest(policy=policy)) as instance,
    ):
        trained = await instance.run(
            ExecutionRequest.python(PythonExecutionRequest(TRAIN, interpreter=python))
        )
        exported = await instance.run(
            ExecutionRequest.python(PythonExecutionRequest(EXPORT, interpreter=python))
        )
    for result in (trained, exported):
        if result.exit_code != 0 or not result.termination.resources_released:
            raise RuntimeError(f"training step failed: {result.stderr.decode()}")
    model = json.loads(exported.stdout)
    score = accuracy(model)
    if score < 0.95:
        raise RuntimeError(f"model accuracy too low: {score}")
    print("Training:", trained.stdout.decode().strip())
    print("Model parameters:", len(model["weights"]) + 1)
    print("Held-out accuracy above 95%:", score >= 0.95)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--connection", required=True, help="rootless Podman connection name")
    parser.add_argument("--image", required=True, help="local image containing Python")
    parser.add_argument(
        "--python", default="/usr/local/bin/python3", help="absolute interpreter path in the image"
    )
    arguments = parser.parse_args()
    asyncio.run(main(arguments.connection, arguments.image, arguments.python))
