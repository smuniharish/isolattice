"""Platform-independent contract tests for the native macOS Seatbelt backend."""

import asyncio
import os
import stat
import sys
from pathlib import Path
from typing import Any

import pytest
from hypothesis import given
from hypothesis import strategies as st

from isolattice import (
    Capability,
    CapabilityState,
    ExecutionRequest,
    MacOSSeatbeltBackend,
    MacOSSeatbeltBackendConfiguration,
    NetworkAccess,
    SandboxCapabilityError,
    SandboxExecutionError,
    SandboxPolicy,
)
from isolattice.backend import PreparationRequest
from isolattice.backends import macos
from isolattice.backends.macos import (
    _Host,
    _parse_status,
    _profile,
    _report,
    _SeatbeltSession,
    _validated_read_only,
)

_SAFE_SEGMENT = st.text(
    alphabet=st.characters(min_codepoint=0x20, max_codepoint=0x7E, exclude_characters='"\\/'),
    min_size=1,
    max_size=8,
).filter(lambda text: text not in {".", ".."})


def session(read_only: tuple[str, ...] = (), workspace: Path | None = None) -> _SeatbeltSession:
    created = _SeatbeltSession(
        read_only_paths=read_only, startup_timeout=1.0, helper_interpreter=sys.executable
    )
    created._workspace = workspace
    return created


def test_report_states_match_the_enforced_profile() -> None:
    report = _report(_Host(None, "15.0"))
    states = {name: evidence.state for name, evidence in report.capabilities.items()}
    assert set(states) == set(Capability)
    assert report.available
    for supported in (
        Capability.FILESYSTEM_ISOLATION,
        Capability.NETWORK_ISOLATION,
        Capability.VERIFIED_TERMINATION,
        Capability.ENVIRONMENT_ISOLATION,
        Capability.PROCESS_LIMIT,
        Capability.SNAPSHOTS,
        Capability.WORKSPACE,
    ):
        assert states[supported] is CapabilityState.SUPPORTED
    for limited in (Capability.PROCESS_ISOLATION, Capability.RESOURCE_LIMITS):
        assert states[limited] is CapabilityState.LIMITED
    for unsupported in (
        Capability.NETWORK_ALLOWLIST,
        Capability.MEMORY_LIMIT,
        Capability.CPU_LIMIT,
        Capability.CHECKPOINTS,
        Capability.INSTANCE_LIMITS,
        Capability.DISK_LIMIT,
    ):
        assert states[unsupported] is CapabilityState.UNSUPPORTED
    assert any("undocumented" in item and "15.0" in item for item in report.limitations)
    assert any("share the host kernel" in item for item in report.limitations)


@pytest.mark.parametrize(("host", "error"), [(_Host("no macOS"), None), (_Host(), "probe")])
def test_unavailable_report_supports_nothing(host: _Host, error: str | None) -> None:
    report = _report(host, error)
    assert not report.available
    assert report.error == (host.problem or error)
    assert {evidence.state for evidence in report.capabilities.values()} == {
        CapabilityState.UNSUPPORTED
    }


@pytest.mark.parametrize(
    ("options", "error"),
    [
        ({"read_only_paths": "/usr"}, TypeError),
        ({"read_only_paths": [b"/usr"]}, TypeError),
        ({"read_only_paths": ["relative"]}, ValueError),
        ({"read_only_paths": ["/"]}, ValueError),
        ({"read_only_paths": ["/usr/../etc"]}, ValueError),
        ({"read_only_paths": ['/usr/"x']}, ValueError),
        ({"read_only_paths": ["/usr/\nx"]}, ValueError),
        ({"state_directory": 3}, TypeError),
        ({"state_directory": "relative"}, ValueError),
        ({"state_directory": "/tmp/a\\b"}, ValueError),
        ({"startup_timeout": True}, TypeError),
        ({"startup_timeout": 0}, ValueError),
        ({"startup_timeout": float("nan")}, ValueError),
    ],
)
def test_constructor_validation(options: dict[str, Any], error: type[Exception]) -> None:
    with pytest.raises(error):
        MacOSSeatbeltBackend(MacOSSeatbeltBackendConfiguration(**options))


def test_read_only_paths_are_normalised() -> None:
    assert _validated_read_only(["/usr/", "/opt//tools"]) == ("/usr", "/opt/tools")


@given(st.lists(_SAFE_SEGMENT, min_size=1, max_size=3), st.sampled_from(['"', "\\", "\n", "\x7f"]))
def test_profile_rejects_paths_that_could_escape_the_string(segments: list[str], bad: str) -> None:
    path = "/" + "/".join(segments) + bad
    with pytest.raises(ValueError, match="quote, backslash or control"):
        _profile([path], [])
    with pytest.raises(ValueError, match="quote, backslash or control"):
        _profile([], [path])


@given(st.lists(_SAFE_SEGMENT, min_size=1, max_size=3))
def test_profile_is_deny_default_and_scopes_each_path(segments: list[str]) -> None:
    writable = "/state/" + "/".join(segments)
    profile = _profile(["/usr", "/System"], [writable])
    lines = profile.splitlines()
    assert lines[:2] == ["(version 1)", "(deny default)"]
    assert '(allow process-exec (subpath "/usr") (subpath "/System"))' in lines
    assert f'(allow file-read* file-write* (subpath "{writable}"))' in lines
    assert lines[-2:] == ["(deny process-fork)", "(deny network*)"]
    assert '(literal "/state")' in profile
    for forbidden in ("mach-lookup", "process-fork)", "network-outbound", "sysctl-write"):
        assert not any(line.startswith("(allow") and forbidden in line for line in lines)
    assert '(sysctl-name-prefix "kern.proc' not in profile


def test_profile_without_read_paths_allows_no_execution() -> None:
    assert "process-exec" not in _profile([], ["/state"])


def test_status_parsing() -> None:
    identity, message = _parse_status(b"I 42 1700000000.000123\n")
    assert identity is not None
    assert (identity.pid, identity.start, message) == (42, "1700000000.000123", "")
    identity, message = _parse_status(b"I 42 1.0\nsandbox setup failed: boom")
    assert identity is not None
    assert message == "sandbox setup failed: boom"
    assert _parse_status(b"launcher setup failed: x") == (None, "launcher setup failed: x")
    assert _parse_status(b"I x 1.0\n")[0] is None
    assert _parse_status(b"") == (None, "the launcher reported no workload")


@pytest.mark.skipif(sys.platform == "darwin", reason="checks the non-macOS behaviour")
def test_non_macos_hosts_are_unavailable_and_fail_closed() -> None:
    backend = MacOSSeatbeltBackend()
    report = asyncio.run(backend.discover())
    assert not report.available
    assert "macOS" in (report.error or "")
    with pytest.raises(SandboxCapabilityError):
        asyncio.run(backend.prepare(PreparationRequest(SandboxPolicy(), "id")))


@pytest.mark.parametrize(
    ("policy", "message"),
    [
        (SandboxPolicy(network=NetworkAccess.ENABLED), "network=NONE"),
        (SandboxPolicy(read_only_root=False), "read-only host"),
        (SandboxPolicy(memory_bytes=1 << 30), "memory_bytes"),
        (SandboxPolicy(cpu_cores=1.0), "cpu_cores"),
        (SandboxPolicy(scratch_bytes=1 << 20), "scratch_bytes"),
        (SandboxPolicy(workspace=True, workspace_bytes=1 << 20), "workspace_bytes"),
    ],
)
def test_prepare_rejects_policies_it_cannot_enforce(
    monkeypatch: pytest.MonkeyPatch, policy: SandboxPolicy, message: str
) -> None:
    monkeypatch.setattr(macos, "_inspect_host", lambda: _Host(None, "15.0"))

    async def no_probe(_: MacOSSeatbeltBackend) -> None:
        raise AssertionError("the probe must not run for a rejected policy")

    monkeypatch.setattr(MacOSSeatbeltBackend, "_probe", no_probe)
    with pytest.raises(SandboxCapabilityError, match=message):
        asyncio.run(MacOSSeatbeltBackend().prepare(PreparationRequest(policy, "id")))


def test_working_directory_maps_workspace_and_scratch(tmp_path: Path) -> None:
    scratch, workspace = tmp_path / "scratch", tmp_path / "workspace"
    (scratch / "sub").mkdir(parents=True)
    (workspace / "project").mkdir(parents=True)
    current = session(workspace=workspace)
    assert current._working_directory(scratch, "/") == scratch.resolve()
    assert current._working_directory(scratch, "/sub") == (scratch / "sub").resolve()
    assert (
        current._working_directory(scratch, "/workspace/project")
        == (workspace / "project").resolve()
    )
    with pytest.raises(SandboxExecutionError):
        current._working_directory(scratch, "/missing")
    with pytest.raises(SandboxExecutionError):
        session()._working_directory(scratch, "/workspace")


@pytest.mark.skipif(sys.platform == "win32", reason="needs POSIX symlinks and modes")
def test_working_directory_rejects_symlinks_out_of_the_base(tmp_path: Path) -> None:
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    (scratch / "out").symlink_to(tmp_path)
    with pytest.raises(SandboxExecutionError, match="invalid"):
        session()._working_directory(scratch, "/out")


@pytest.mark.skipif(sys.platform == "win32", reason="needs POSIX symlinks and modes")
def test_executables_must_lie_under_read_only_paths(tmp_path: Path) -> None:
    allowed, other = tmp_path / "allowed", tmp_path / "other"
    allowed.mkdir()
    other.mkdir()
    for directory in (allowed, other):
        tool = directory / "tool"
        tool.write_text("#!/bin/sh\n")
        tool.chmod(tool.stat().st_mode | stat.S_IXUSR)
    (allowed / "escape").symlink_to(other / "tool")
    current = session(read_only=(os.path.realpath(allowed),))
    path = {"PATH": f"relative:{allowed}"}
    assert current._executable("tool", path) == str(allowed / "tool")
    assert current._executable(str(allowed / "tool"), path) == str(allowed / "tool")
    with pytest.raises(SandboxExecutionError, match="outside the read-only paths"):
        current._executable(str(other / "tool"), path)
    with pytest.raises(SandboxExecutionError, match="outside the read-only paths"):
        current._executable("escape", path)
    with pytest.raises(SandboxExecutionError, match="absolute"):
        current._executable("bin/tool", path)
    with pytest.raises(SandboxExecutionError, match="not found"):
        current._executable("missing", path)


def test_environment_is_explicit(tmp_path: Path) -> None:
    environment = session()._environment(
        tmp_path, ExecutionRequest(argv=("true",), environment={"PATH": "/bin", "A": "1"})
    )
    assert environment == {"PATH": "/bin", "TMPDIR": f"{tmp_path}/", "A": "1"}
