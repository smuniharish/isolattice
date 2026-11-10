"""Execute ``isolattice_notebook.ipynb`` headlessly in a real Jupyter kernel.

The notebook is what a user would open in JupyterLab; this runner executes it with
``nbclient`` against an ``ipykernel`` started from the current interpreter, after
replacing the cell tagged ``parameters`` with the command-line values. Any cell
error fails the run, and the cells' printed output is echoed. On Linux and macOS
the kernel channels use IPC sockets; Windows kernels can only use localhost TCP.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path
from typing import cast

import nbformat
from jupyter_client.manager import AsyncKernelManager
from nbclient import NotebookClient
from nbformat import NotebookNode

NOTEBOOK = Path(__file__).with_name("isolattice_notebook.ipynb")


async def main(connection: str, image: str, python: str) -> None:
    # as_version=4 always yields a single v4 notebook node.
    notebook = cast("NotebookNode", nbformat.read(NOTEBOOK, as_version=4))
    parameters = [cell for cell in notebook.cells if "parameters" in cell.metadata.get("tags", ())]
    if len(parameters) != 1:
        raise RuntimeError("the notebook must have exactly one parameters cell")
    parameters[0].source = f"CONNECTION = {connection!r}\nIMAGE = {image!r}\nPYTHON = {python!r}"
    # IPC keeps kernel traffic on owner-only Unix sockets; Windows only offers TCP.
    transport = "tcp" if sys.platform == "win32" else "ipc"
    manager = AsyncKernelManager(kernel_name="python3", transport=transport)
    client = NotebookClient(notebook, km=manager, timeout=180, allow_errors=False)
    try:
        await client.async_execute()
    finally:
        # nbclient does not shut down a kernel manager it was given, so the runner does.
        if await manager.is_alive():
            await manager.shutdown_kernel()
    for cell in notebook.cells:
        for output in cell.get("outputs", ()):
            if output.get("output_type") == "stream" and output.get("name") == "stdout":
                print(output["text"], end="")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--connection", required=True, help="rootless Podman connection name")
    parser.add_argument("--image", required=True, help="local image containing Python")
    parser.add_argument(
        "--python", default="/usr/local/bin/python3", help="absolute interpreter path in the image"
    )
    arguments = parser.parse_args()
    # pyzmq needs add_reader, which the default Windows proactor loop lacks.
    loop_factory = asyncio.SelectorEventLoop if sys.platform == "win32" else None
    asyncio.run(
        main(arguments.connection, arguments.image, arguments.python), loop_factory=loop_factory
    )
