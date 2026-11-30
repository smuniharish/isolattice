"""Deployment hardening for the production examples on a real rootless Podman engine.

Each production example runs as a deployed service would: in a scrubbed
environment holding a host-only canary secret, with ``-X dev -W error`` so any
unexpected warning or unclosed resource fails the run. A runner inspects every
workload container right after Podman creates it, independently of the backend's
own checks, and the engine is compared before and after for leftover resources.
"""

import json
import os
import re
import shutil
import subprocess
import sys
import uuid
from collections.abc import Callable
from pathlib import Path

import pytest

from isolattice.backends import podman

pytestmark = pytest.mark.podman

_ROOT = Path(__file__).resolve().parents[2]
_EXAMPLES = _ROOT / "examples" / "17-production-workflows"
_LABEL = podman._OWNER_LABEL
_SLOW_CALLBACK = re.compile(r"Executing <.*> took (\d+\.\d+) seconds")
_KEPT_VARIABLES = (
    "PATH",
    "PATHEXT",
    "SYSTEMROOT",
    "SYSTEMDRIVE",
    "WINDIR",
    "COMSPEC",
    "TEMP",
    "TMP",
    "TMPDIR",
    "HOME",
    "USERPROFILE",
    "APPDATA",
    "LOCALAPPDATA",
    "PROGRAMDATA",
    "XDG_RUNTIME_DIR",
    "XDG_CONFIG_HOME",
    "XDG_DATA_HOME",
)

_RUNNER = r"""
import runpy
import sys

from isolattice.backends import podman

records, script = sys.argv[1], sys.argv[2]
sys.argv = [script, *sys.argv[3:]]
original = podman._invoke


async def invoke(engine, operation, *args, **options):
    result = await original(engine, operation, *args, **options)
    if operation == "container creation":
        identifier = result.stdout.decode().strip()
        inspected = await original(
            engine, "hardening inspection", "container", "inspect", identifier,
            "--format", "{{json .}}",
        )
        with open(records, "a", encoding="utf-8") as stream:
            stream.write(inspected.stdout.decode().strip() + "\n")
    return result


podman._invoke = invoke
runpy.run_path(script, run_name="__main__")
"""


def _owned(connection: str) -> set[str]:
    executable = shutil.which("podman")
    assert executable is not None
    found: set[str] = set()
    for query in (("ps", "-a"), ("pod", "ps"), ("volume", "ls")):
        output = subprocess.run(
            [executable, f"--connection={connection}", *query, "--filter", f"label={_LABEL}", "-q"],
            check=True,
            capture_output=True,
            timeout=60,
        ).stdout
        found.update(f"{query[0]}:{line}" for line in output.decode().split())
    return found


@pytest.mark.parametrize(
    "filename",
    [
        "podman_multi_tenant.py",
        "podman_code_runner_service.py",
        "podman_failover.py",
        "podman_production_service.py",
    ],
)
def test_production_example_is_hardened_when_deployed(
    podman_config: tuple[str, str],
    filename: str,
    tmp_path: Path,
    unexpected_example_stderr: Callable[[str, bytes], list[bytes]],
) -> None:
    connection, image = podman_config
    canary = f"isolattice-canary-{uuid.uuid4().hex}"
    environment = {key: os.environ[key] for key in _KEPT_VARIABLES if key in os.environ}
    environment.update(
        PYTHONPATH=str(_ROOT / "src"),
        PYTHONIOENCODING="utf-8",
        ISOLATTICE_DEPLOYMENT_SECRET=canary,
    )
    runner = tmp_path / "runner.py"
    runner.write_text(_RUNNER, encoding="utf-8")
    records = tmp_path / "containers.jsonl"
    before = _owned(connection)
    completed = subprocess.run(
        [
            sys.executable,
            "-X",
            "dev",
            "-W",
            "error",
            str(runner),
            str(records),
            str(_EXAMPLES / filename),
            "--connection",
            connection,
            "--image",
            image,
        ],
        env=environment,
        cwd=tmp_path,
        capture_output=True,
        timeout=300,
        check=False,
    )
    assert completed.returncode == 0, (completed.stdout, completed.stderr)
    # Dev mode reports slow callbacks; spawning the Podman client blocks briefly on Windows.
    for raw_line in unexpected_example_stderr(filename, completed.stderr):
        line = raw_line.decode(errors="replace")
        slow = _SLOW_CALLBACK.fullmatch(line)
        assert slow is not None, completed.stderr
        assert float(slow.group(1)) < 1.0, line
    assert canary.encode() not in completed.stdout
    assert not _owned(connection) - before, "the example left owned engine resources"
    lines = records.read_text(encoding="utf-8").splitlines() if records.exists() else []
    assert lines, "the example created no workload containers"
    for line in lines:
        assert canary not in line
        data = json.loads(line)
        host, config = data["HostConfig"], data["Config"]
        assert data["Config"]["Labels"].get(_LABEL)
        assert host["ReadonlyRootfs"] is True
        assert host["Privileged"] is False
        assert host.get("CapAdd") in (None, [])
        assert data.get("EffectiveCaps") in (None, [])
        assert "no-new-privileges" in host["SecurityOpt"]
        assert config["User"] == "65534:65534"
        assert host["NetworkMode"] == "none"
        assert host.get("PortBindings") in (None, {})
        for mode in ("PidMode", "IpcMode", "UTSMode", "CgroupMode"):
            assert host[mode] == "private", mode
        assert host["RestartPolicy"]["Name"] == "no"
        assert not any(
            mount.get("Type") == "bind" and not mount.get("Destination", "").startswith("/run/")
            for mount in data.get("Mounts", [])
        )
