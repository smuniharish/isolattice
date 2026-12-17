"""Process a host dataset in a sandbox: read-only input, writable output, no network.

The CSV is bind-mounted read-only at ``/data`` and an output directory is mounted
writable at ``/output``. The aggregation runs in Python inside the container with
networking disabled and a memory limit, and writes a JSON summary that the host
reads back after the instance was released. An attempt by the workload to modify
its input fails, and the host copy is checked afterwards.
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import json
import shutil
import tempfile
import uuid
from pathlib import Path

from isolattice import (
    BindMount,
    ExecutionRequest,
    PodmanBackend,
    PodmanBackendConfiguration,
    PythonExecutionRequest,
    Sandbox,
    SandboxConfiguration,
    SandboxCreateRequest,
    SandboxPolicy,
)

ROWS = [
    ("north", "widget", 4, 2.50),
    ("south", "widget", 7, 2.50),
    ("north", "gadget", 1, 19.99),
    ("east", "gadget", 3, 19.99),
    ("south", "widget", 2, 2.50),
    ("east", "widget", 10, 2.25),
]

AGGREGATE = """
import csv, json
totals = {}
with open("/data/sales.csv", newline="") as handle:
    for row in csv.DictReader(handle):
        revenue = int(row["quantity"]) * float(row["price"])
        totals[row["region"]] = round(totals.get(row["region"], 0.0) + revenue, 2)
try:
    open("/data/sales.csv", "a").write("tampered\\n")
    tamper = "written"
except OSError:
    tamper = "denied"
with open("/data/sales.csv") as handle:
    rows = sum(1 for _ in handle) - 1
with open("/output/summary.json", "w") as handle:
    json.dump({"revenue_by_region": totals, "rows": rows}, handle)
print("input write:", tamper)
"""


async def main(connection: str, image: str, python: str, root: Path) -> None:
    data = root / "data"
    output = root / "output"
    data.mkdir()
    output.mkdir()
    # The rootless workload runs as a mapped nobody user, not as the host owner.
    output.chmod(0o777)
    source = data / "sales.csv"
    with source.open("w", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(("region", "product", "quantity", "price"))
        writer.writerows(ROWS)
    original = source.read_bytes()
    policy = SandboxPolicy(
        memory_bytes=256 * 1024 * 1024,
        mounts=(BindMount(str(data), "/data"), BindMount(str(output), "/output", read_only=False)),
        execution_timeout=60,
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
        result = await instance.run(
            ExecutionRequest.python(PythonExecutionRequest(AGGREGATE, interpreter=python))
        )
    if result.exit_code != 0 or not result.termination.resources_released:
        raise RuntimeError(f"aggregation failed: {result.stderr.decode()}")
    summary = json.loads((output / "summary.json").read_text())
    expected = {"east": 82.47, "north": 29.99, "south": 22.5}
    if summary["revenue_by_region"] != expected or summary["rows"] != len(ROWS):
        raise RuntimeError(f"unexpected summary: {summary}")
    print(result.stdout.decode().strip().capitalize())
    print("Rows processed:", summary["rows"])
    for region, revenue in sorted(summary["revenue_by_region"].items()):
        print(f"Revenue {region}: {revenue:.2f}")
    print("Host input unchanged:", source.read_bytes() == original)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--connection", required=True, help="rootless Podman connection name")
    parser.add_argument("--image", required=True, help="local image containing Python")
    parser.add_argument(
        "--python", default="/usr/local/bin/python3", help="absolute interpreter path in the image"
    )
    arguments = parser.parse_args()
    # tempfile.mkdtemp() is owner-only; on Windows the Podman machine could not read it.
    workdir = Path(tempfile.gettempdir()) / f"isolattice-data-{uuid.uuid4().hex}"
    workdir.mkdir()
    try:
        asyncio.run(main(arguments.connection, arguments.image, arguments.python, workdir))
    finally:
        shutil.rmtree(workdir)
