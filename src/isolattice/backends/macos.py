"""Native macOS backend built on the Seatbelt sandbox.

Each execution runs one process under a Seatbelt profile applied with
``sandbox_init`` by a trusted launcher. The profile denies everything by
default. It then allows reads and execution of the configured read-only paths,
writes to a per-execution scratch directory and the optional instance
workspace, a few devices, and a fixed set of hardware and kernel version
sysctls. It denies network access, process creation, Mach and IPC services,
and signals or inspection of other processes.

Because the workload cannot create processes, the execution is exactly one
process, identified by its PID and start time. The launcher is that process's
parent: it forwards SIGTERM, delivers SIGKILL on request, reaps the workload
and exits with its status. It also kills the workload if its lifeline pipe
closes, which happens when the calling process exits for any reason.

Seatbelt profiles (SBPL) and ``sandbox_init`` are private, undocumented
Apple interfaces. Discovery therefore runs a self-probe that confirms each
denial on the current host before the backend reports itself available.
"""

from __future__ import annotations

import asyncio
import contextlib
import ctypes
import errno
import functools
import json
import math
import os
import platform
import re
import select
import signal
import sys
import tempfile
import uuid
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, override

from .._async import raise_combined, run_owned, settle
from ..backend import (
    Backend,
    BackendSession,
    Boundary,
    BoundaryCreationRequest,
    BoundaryStartRequest,
    BoundaryTerminationRequest,
    ExitCodeRequest,
    PreparationRequest,
    WorkspaceExportRequest,
    WorkspaceImportRequest,
    _cleanup_failed_preparation,
)
from ..errors import SandboxBackendError, SandboxCapabilityError, SandboxExecutionError
from ..models import (
    BackendReport,
    Capability,
    CapabilityEvidence,
    CapabilityState,
    ExecutionRequest,
    NetworkAccess,
    TerminationReport,
)
from ..termination import (
    BoundaryState,
    DriverTerminationRequest,
    Observation,
    TerminationDriver,
    TerminationSignalRequest,
    terminate_boundary,
)
from ._native import (
    export_tree,
    import_tree,
    read_status,
    reap,
    remove_tree,
    require_supported,
    resolve_interpreter,
)

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

BACKEND_NAME = "macos-seatbelt"
DEFAULT_READ_ONLY_PATHS = (
    "/usr",
    "/bin",
    "/sbin",
    "/System",
    "/Library/Apple",
    "/private/etc",
    "/private/var/db/dyld",
    "/private/var/select",
)
_HELPER = Path(__file__).with_name("_macos_helper.py")
_DEFAULT_PATH = "/usr/bin:/bin:/usr/sbin:/sbin"
_MAX_CONFIG_BYTES = 1024 * 1024
_UNSAFE_CHARACTERS = re.compile(r'["\\\x00-\x1f\x7f]')
_PROC_PIDTBSDINFO = 3
# Kernel identification sysctls that libSystem and interpreters read at startup;
# os.uname() fails without them. Process tables (kern.proc.*) stay denied.
_SYSCTL_NAMES = (
    "kern.argmax",
    "kern.boottime",
    "kern.hostname",
    "kern.iossupportversion",
    "kern.maxfilesperproc",
    "kern.ngroups",
    "kern.osproductversion",
    "kern.osrelease",
    "kern.ostype",
    "kern.osvariant_status",
    "kern.osversion",
    "kern.secure_kernel",
    "kern.usrstack64",
    "kern.version",
    "sysctl.proc_cputype",
    "vm.footprint_suspend",
)
_SYSCTL_PREFIXES = ("hw.",)
_LAUNCHER_STOP_SECONDS = 5.0


class _BsdInfo(ctypes.Structure):
    _fields_ = (
        ("flags", ctypes.c_uint32),
        ("status", ctypes.c_uint32),
        ("xstatus", ctypes.c_uint32),
        ("pid", ctypes.c_uint32),
        ("ppid", ctypes.c_uint32),
        ("ids", ctypes.c_uint32 * 6),
        ("reserved", ctypes.c_uint32),
        ("comm", ctypes.c_char * 16),
        ("name", ctypes.c_char * 32),
        ("nfiles", ctypes.c_uint32),
        ("pgid", ctypes.c_uint32),
        ("pjobc", ctypes.c_uint32),
        ("tdev", ctypes.c_uint32),
        ("tpgid", ctypes.c_uint32),
        ("nice", ctypes.c_int32),
        ("start_seconds", ctypes.c_uint64),
        ("start_microseconds", ctypes.c_uint64),
    )


@functools.cache
def _libsystem() -> ctypes.CDLL:
    library = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
    library.proc_pidinfo.argtypes = (
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_uint64,
        ctypes.c_void_p,
        ctypes.c_int,
    )
    library.proc_pidinfo.restype = ctypes.c_int
    return library


def _start_time(pid: int) -> str | None:
    """Return the start time of ``pid``, or ``None`` when no such process exists."""
    info = _BsdInfo()
    size = _libsystem().proc_pidinfo(
        pid, _PROC_PIDTBSDINFO, 0, ctypes.byref(info), ctypes.sizeof(info)
    )
    if size == ctypes.sizeof(info) and info.pid == pid:
        return f"{info.start_seconds}.{info.start_microseconds:06d}"
    failure = ctypes.get_errno()
    if failure == errno.ESRCH:
        return None
    raise SandboxBackendError(f"proc_pidinfo failed for the workload: errno {failure}")


@dataclass(frozen=True, slots=True)
class _Identity:
    pid: int
    start: str

    def alive(self) -> bool:
        return _start_time(self.pid) == self.start

    def signal(self, number: int) -> bool:
        """Signal the process only while its PID still has the recorded start time."""
        if not self.alive():
            return False
        with contextlib.suppress(ProcessLookupError):
            os.kill(self.pid, number)
        return True


@dataclass(frozen=True, slots=True)
class _Host:
    problem: str | None = None
    version: str = ""


def _library_problem() -> str | None:
    try:
        library = _libsystem()
    except (OSError, AttributeError) as error:
        return f"libSystem could not be loaded: {type(error).__name__}"
    return None if hasattr(library, "sandbox_init") else "sandbox_init is unavailable"


def _inspect_host() -> _Host:
    if sys.platform != "darwin":
        return _Host("the Seatbelt backend requires macOS")
    if not hasattr(select, "kqueue"):
        return _Host("kqueue is unavailable")
    problem = _library_problem()
    if problem is not None:
        return _Host(problem)
    version = platform.mac_ver()[0]
    if ctypes.sizeof(_BsdInfo) != 136:
        return _Host("unexpected proc_bsdinfo layout")
    return _Host(None, version)


def _report(host: _Host, error: str | None = None) -> BackendReport:
    available = host.problem is None and error is None

    def evidence(state: CapabilityState, detail: str) -> CapabilityEvidence:
        return CapabilityEvidence(state if available else CapabilityState.UNSUPPORTED, detail)

    unsupported = CapabilityState.UNSUPPORTED
    capabilities = {
        Capability.FILESYSTEM_ISOLATION: evidence(
            CapabilityState.SUPPORTED,
            "Seatbelt deny-default profile: reads and execution only under the configured "
            "read-only paths, writes only to the per-execution scratch directory and the "
            "workspace; a self-probe verifies denied reads, writes and hard links",
        ),
        Capability.NETWORK_ISOLATION: evidence(
            CapabilityState.SUPPORTED,
            "the profile denies every network operation; a self-probe verifies that a "
            "loopback connect is denied",
        ),
        Capability.NETWORK_ALLOWLIST: CapabilityEvidence(
            unsupported,
            "Seatbelt network filters match only any host or localhost, so an IP "
            "allowlist cannot be expressed",
        ),
        Capability.PROCESS_ISOLATION: evidence(
            CapabilityState.LIMITED,
            "the workload cannot create, signal or inspect other processes or reach Mach "
            "services, but it runs as the calling user in the host process namespace",
        ),
        Capability.VERIFIED_TERMINATION: evidence(
            CapabilityState.SUPPORTED,
            "process creation is denied, so the boundary is one process identified by PID "
            "and start time; its launcher reaps it and kills it if the caller exits",
        ),
        Capability.ENVIRONMENT_ISOLATION: evidence(
            CapabilityState.SUPPORTED,
            "the host environment is not inherited; only explicit values, PATH and TMPDIR",
        ),
        Capability.RESOURCE_LIMITS: evidence(
            CapabilityState.LIMITED,
            "only the process count is bounded; memory, CPU and disk are not limited",
        ),
        Capability.MEMORY_LIMIT: CapabilityEvidence(
            unsupported, "macOS offers no enforceable per-process memory ceiling to Seatbelt"
        ),
        Capability.CPU_LIMIT: CapabilityEvidence(
            unsupported, "macOS offers no CPU quota for an unprivileged process"
        ),
        Capability.PROCESS_LIMIT: evidence(
            CapabilityState.SUPPORTED,
            "the profile denies fork and posix_spawn, so every execution is one process",
        ),
        Capability.SNAPSHOTS: evidence(
            CapabilityState.SUPPORTED, "cold tar snapshots of the instance workspace"
        ),
        Capability.CHECKPOINTS: CapabilityEvidence(
            unsupported, "macOS has no process checkpoint/restore facility"
        ),
        Capability.INSTANCE_LIMITS: CapabilityEvidence(
            unsupported, "there is no aggregate memory or CPU accounting for an instance"
        ),
        Capability.DISK_LIMIT: CapabilityEvidence(
            unsupported, "scratch directories and workspaces have no quota"
        ),
        Capability.WORKSPACE: evidence(
            CapabilityState.SUPPORTED,
            "private host directory, the working directory for cwd /workspace",
        ),
        Capability.PAUSE: CapabilityEvidence(
            CapabilityState.UNSUPPORTED,
            "macOS has no freezer that atomically stops a process tree; SIGSTOP races forks",
        ),
        Capability.BIND_MOUNTS: CapabilityEvidence(
            CapabilityState.UNSUPPORTED, "the Seatbelt backend has no mount namespace"
        ),
        Capability.RESOURCE_MONITORING: CapabilityEvidence(
            CapabilityState.UNSUPPORTED, "the Seatbelt backend has no resource accounting group"
        ),
    }
    version = f" (macOS {host.version})" if host.version else ""
    return BackendReport(
        name=BACKEND_NAME,
        available=available,
        capabilities=capabilities,
        limitations=(
            "Seatbelt profiles and sandbox_init are private, undocumented Apple "
            f"interfaces; discovery re-verifies every denial on this host{version}.",
            "Workloads run as the calling user and share the host kernel; kernel exploits "
            "are out of scope.",
            "The configured read-only paths, the names of their ancestor directories, the "
            "root directory listing, the host name and hardware sysctls are visible.",
            "Workloads cannot create processes, so a shell can only exec one command.",
            "Executables must lie under the read-only paths; workspace files cannot be "
            "executed directly.",
            "User and group lookups and other Mach services are unavailable.",
            "Only network=NONE is supported; memory, CPU, disk and instance budgets are "
            "not enforced.",
            "If another process of the same user kills a launcher, termination kills its "
            "workload by verified PID and start time.",
        ),
        error=host.problem or error,
    )


def _check_path(value: str, what: str) -> str:
    if _UNSAFE_CHARACTERS.search(value):
        raise ValueError(f"{what} {value!r} contains a quote, backslash or control character")
    return value


def _real(path: str) -> str:
    return _check_path(os.path.realpath(path), "resolved path")


def _quote(path: str) -> str:
    return '"' + _check_path(path, "profile path") + '"'


def _ancestors(paths: Iterable[str]) -> list[str]:
    found: set[str] = set()
    for path in paths:
        current = PurePosixPath(path).parent
        while str(current) != "/":
            found.add(str(current))
            current = current.parent
    return sorted(found)


def _profile(read_only: Sequence[str], writable: Sequence[str]) -> str:
    """Build the deny-default SBPL profile for one execution."""
    readable = " ".join(f"(subpath {_quote(path)})" for path in read_only)
    metadata = " ".join(
        f"(literal {_quote(path)})"
        for path in sorted({"/", "/etc", "/tmp", "/var", *_ancestors([*read_only, *writable])})
    )
    sysctls = " ".join(
        [f"(sysctl-name {_quote(name)})" for name in _SYSCTL_NAMES]
        + [f"(sysctl-name-prefix {_quote(prefix)})" for prefix in _SYSCTL_PREFIXES]
    )
    rules = [
        "(version 1)",
        "(deny default)",
        '(allow file-read-data (literal "/"))',
        f"(allow file-read-metadata {metadata})",
    ]
    if readable:
        rules += [f"(allow file-read* {readable})", f"(allow process-exec {readable})"]
    rules += [f"(allow file-read* file-write* (subpath {_quote(path)}))" for path in writable]
    rules += [
        '(allow file-read* file-write-data (literal "/dev/null"))',
        '(allow file-read* (literal "/dev/random") (literal "/dev/urandom") (literal "/dev/zero"))',
        f"(allow sysctl-read {sysctls})",
        "(allow signal (target self))",
        "(allow process-info* (target self))",
        "(deny process-fork)",
        "(deny network*)",
    ]
    return "\n".join(rules) + "\n"


def _parse_status(data: bytes) -> tuple[_Identity | None, str]:
    if data.startswith(b"I "):
        line, _, rest = data.partition(b"\n")
        parts = line.split()
        if len(parts) == 3 and parts[1].isdigit():
            identity = _Identity(int(parts[1]), parts[2].decode("ascii", "replace"))
            return identity, rest.decode("utf-8", "replace")
    return None, data.decode("utf-8", "replace") or "the launcher reported no workload"


async def _spawn(
    interpreter: str,
    configuration: dict[str, object],
    state: Path,
    *,
    stdin: int,
) -> tuple[asyncio.subprocess.Process, int, int]:
    """Start the launcher; return it, its status pipe and the lifeline write end."""
    payload = json.dumps({**configuration, "parent": os.getpid()}).encode()
    if len(payload) > _MAX_CONFIG_BYTES:
        raise SandboxExecutionError("the execution configuration is too large")
    config_path = state / f".config-{uuid.uuid4().hex}"
    config_fd = os.open(config_path, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600)
    read_status_fd, write_status_fd = os.pipe()
    read_lifeline, write_lifeline = os.pipe()
    try:
        config_path.unlink()
        os.write(config_fd, payload)
        os.lseek(config_fd, 0, os.SEEK_SET)
        process = await asyncio.create_subprocess_exec(
            interpreter,
            "-I",
            "-S",
            str(_HELPER),
            str(config_fd),
            str(write_status_fd),
            str(read_lifeline),
            stdin=stdin,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env={},
            pass_fds=(config_fd, write_status_fd, read_lifeline),
        )
    except BaseException as error:
        os.close(read_status_fd)
        os.close(write_lifeline)
        if isinstance(error, OSError):
            raise SandboxExecutionError(
                f"could not start the macOS launcher: {type(error).__name__}"
            ) from error
        raise
    finally:
        os.close(config_fd)
        os.close(write_status_fd)
        os.close(read_lifeline)
    return process, read_status_fd, write_lifeline


@dataclass(slots=True)
class _Execution:
    scratch: Path
    process: asyncio.subprocess.Process | None = None
    identity: _Identity | None = None
    lifeline: int | None = None

    def close_lifeline(self) -> None:
        if self.lifeline is not None:
            os.close(self.lifeline)
            self.lifeline = None


async def _launch(
    interpreter: str,
    configuration: dict[str, object],
    state: Path,
    execution: _Execution,
    timeout: float,  # noqa: ASYNC109
    *,
    stdin: int,
) -> str:
    """Start a launcher for ``execution``; return any setup failure message."""
    process, status, lifeline = await _spawn(interpreter, configuration, state, stdin=stdin)
    execution.process, execution.lifeline = process, lifeline
    try:
        identity, message = _parse_status(await read_status(status, timeout))
    except BaseException:
        await _stop(execution)
        raise
    execution.identity = identity
    if message or identity is None:
        await _stop(execution)
        return message or "the launcher reported no workload"
    return ""


async def _stop(execution: _Execution) -> None:
    """Kill a launcher's workload through its lifeline, then reap the launcher."""
    execution.close_lifeline()
    process = execution.process
    if process is not None:
        try:
            async with asyncio.timeout(_LAUNCHER_STOP_SECONDS):
                await process.wait()
        except TimeoutError:
            await reap(process, "macOS")
    if sys.platform == "darwin" and execution.identity is not None:
        await asyncio.to_thread(execution.identity.signal, signal.SIGKILL)


def _validated_read_only(paths: Sequence[str]) -> tuple[str, ...]:
    if isinstance(paths, str):
        raise TypeError("read_only_paths must be a sequence of paths")
    result: list[str] = []
    for item in paths:
        if not isinstance(item, str):
            raise TypeError("read_only_paths must contain strings")
        path = PurePosixPath(_check_path(item, "read-only path"))
        if not path.is_absolute() or ".." in path.parts or str(path) == "/":
            raise ValueError(f"read-only path {item!r} must be absolute and not /")
        result.append(str(path))
    return tuple(result)


def _overlaps(first: str, second: str) -> bool:
    a, b = PurePosixPath(first), PurePosixPath(second)
    return a == b or a.is_relative_to(b) or b.is_relative_to(a)


@dataclass(frozen=True, slots=True)
class MacOSSeatbeltBackendConfiguration:
    """Settings for the macOS Seatbelt backend.

    Attributes:
        read_only_paths: Host paths that workloads may read and execute from. Add
            an interpreter's installation prefix, such as ``sys.base_prefix``, to
            run that interpreter. They are normalized to a tuple.
        state_directory: Parent of the per-instance state directories, which hold
            scratch directories and workspaces; defaults to the temporary directory.
            It must not overlap a read-only path.
        startup_timeout: Seconds allowed for the launcher to apply the profile.
        helper_interpreter: Python interpreter that runs the trusted launcher;
            defaults to ``sys.executable``.
    """

    read_only_paths: Sequence[str] = DEFAULT_READ_ONLY_PATHS
    state_directory: str | os.PathLike[str] | None = None
    startup_timeout: float = 15.0
    helper_interpreter: str | os.PathLike[str] | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "read_only_paths", _validated_read_only(self.read_only_paths))
        if self.state_directory is not None:
            if not isinstance(self.state_directory, (str, os.PathLike)):
                raise TypeError("state_directory must be a path")
            if not PurePosixPath(os.fspath(self.state_directory)).is_absolute():
                raise ValueError("state_directory must be absolute")
            _check_path(os.fspath(self.state_directory), "state_directory")
        timeout = self.startup_timeout
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
            raise TypeError("startup_timeout must be a number")
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("startup_timeout must be finite and positive")
        resolve_interpreter(self.helper_interpreter)


class MacOSSeatbeltBackend(Backend):
    """Run single-process workloads under a deny-default macOS Seatbelt profile."""

    def __init__(self, configuration: MacOSSeatbeltBackendConfiguration | None = None, /) -> None:
        if configuration is None:
            configuration = MacOSSeatbeltBackendConfiguration()
        if not isinstance(configuration, MacOSSeatbeltBackendConfiguration):
            raise TypeError("configuration must be a MacOSSeatbeltBackendConfiguration")
        state_directory = configuration.state_directory
        self._read_only_paths = tuple(configuration.read_only_paths)
        self._state_directory = None if state_directory is None else Path(state_directory)
        self._startup_timeout = float(configuration.startup_timeout)
        self._helper_interpreter = resolve_interpreter(configuration.helper_interpreter)

    def _exposed_paths(self) -> tuple[str, ...]:
        exposed: list[str] = []
        for path in self._read_only_paths:
            if os.path.lexists(path):
                real = _real(path)
                if real == "/":
                    raise SandboxCapabilityError(f"read-only path {path!r} resolves to /")
                if real not in exposed:
                    exposed.append(real)
        return tuple(exposed)

    def _new_state(self, prefix: str) -> Path:
        state = Path(_real(tempfile.mkdtemp(prefix=prefix, dir=self._state_directory)))
        try:
            for path in self._exposed_paths():
                if _overlaps(path, str(state)):
                    raise SandboxCapabilityError(
                        f"read-only path {path!r} overlaps the sandbox state directory"
                    )
        except BaseException:
            remove_tree(state)
            raise
        return state

    @override
    async def discover(self) -> BackendReport:
        host = await asyncio.to_thread(_inspect_host)
        if host.problem is not None:
            return _report(host)
        try:
            await run_owned(self._probe())
        except (SandboxBackendError, SandboxCapabilityError, SandboxExecutionError) as error:
            return _report(host, str(error))
        return _report(host)

    async def _probe(self) -> None:
        """Apply the profile once and confirm each denial without running a workload."""
        try:
            state = await asyncio.to_thread(self._new_state, "isolattice-probe-")
        except OSError as error:
            raise SandboxCapabilityError(
                f"the Seatbelt probe could not create its state: {type(error).__name__}"
            ) from error
        execution = _Execution(state / "scratch")
        try:

            def stage() -> None:
                execution.scratch.mkdir(mode=0o700)
                (state / "secret").write_bytes(b"isolattice probe secret\n")

            await asyncio.to_thread(stage)
            scratch = str(execution.scratch)
            message = await _launch(
                self._helper_interpreter,
                {
                    "probe": True,
                    "profile": _profile(await asyncio.to_thread(self._exposed_paths), [scratch]),
                    "executable": "",
                    "argv": [],
                    "environment": {},
                    "cwd": scratch,
                    "inside": scratch + "/inside",
                    "outside": str(state / "outside"),
                    "secret": str(state / "secret"),
                    "link": scratch + "/link",
                },
                state,
                execution,
                self._startup_timeout,
                stdin=asyncio.subprocess.DEVNULL,
            )
            if message:
                raise SandboxCapabilityError(f"the Seatbelt probe failed: {message}")
            process = execution.process
            if process is None:
                raise SandboxBackendError("the Seatbelt probe did not start")
            async with asyncio.timeout(self._startup_timeout):
                code = await process.wait()
            if code != 0:
                raise SandboxCapabilityError(f"the Seatbelt probe exited with status {code}")
        except TimeoutError as error:
            raise SandboxCapabilityError("the Seatbelt probe timed out") from error
        except OSError as error:
            raise SandboxCapabilityError(
                f"the Seatbelt probe could not run: {type(error).__name__}"
            ) from error
        finally:
            await _stop(execution)
            await asyncio.to_thread(remove_tree, state)

    @override
    async def prepare(self, preparation: PreparationRequest, /) -> BackendSession:
        policy = preparation.policy
        sandbox_id = preparation.sandbox_id
        host = await asyncio.to_thread(_inspect_host)
        if host.problem is not None:
            raise SandboxCapabilityError(host.problem)
        if policy.network is not NetworkAccess.NONE:
            raise SandboxCapabilityError("the Seatbelt backend supports only network=NONE")
        if not policy.read_only_root:
            raise SandboxCapabilityError("the Seatbelt backend always uses a read-only host")
        for name, value in (
            ("memory_bytes", policy.memory_bytes),
            ("cpu_cores", policy.cpu_cores),
            ("scratch_bytes", policy.scratch_bytes),
            ("workspace_bytes", policy.workspace_bytes),
            ("instance_budget", policy.instance_budget),
        ):
            if value is not None:
                raise SandboxCapabilityError(f"the Seatbelt backend cannot enforce {name}")
        require_supported(policy, _report(host))
        await run_owned(self._probe())
        session = _SeatbeltSession(
            read_only_paths=await asyncio.to_thread(self._exposed_paths),
            startup_timeout=self._startup_timeout,
            helper_interpreter=self._helper_interpreter,
        )
        try:

            def allocate() -> None:
                state = self._new_state(f"isolattice-{sandbox_id[:12]}-")
                session.allocate(state, policy.workspace)

            await run_owned(asyncio.to_thread(allocate))
        except BaseException as error:
            if isinstance(error, OSError):
                wrapped = SandboxBackendError(f"instance allocation failed: {type(error).__name__}")
                wrapped.__cause__ = error
                error = wrapped
            await _cleanup_failed_preparation(session, error, "macOS instance preparation failed")
        return session


class _SeatbeltSession(BackendSession):
    backend_name = BACKEND_NAME

    def __init__(
        self,
        *,
        read_only_paths: tuple[str, ...],
        startup_timeout: float,
        helper_interpreter: str,
    ) -> None:
        self._read_only_paths = read_only_paths
        self._startup_timeout = startup_timeout
        self._helper_interpreter = helper_interpreter
        self._state: Path | None = None
        self._workspace: Path | None = None
        self._executions: dict[str, _Execution] = {}

    @property
    @override
    def workspace_path(self) -> str | None:
        return None if self._workspace is None else "/workspace"

    def allocate(self, state: Path, workspace: bool) -> None:
        self._state = state
        if workspace:
            self._workspace = state / "workspace"
            self._workspace.mkdir(mode=0o700)

    def _require_state(self) -> Path:
        if self._state is None:
            raise SandboxBackendError("the Seatbelt instance is not allocated")
        return self._state

    def _working_directory(self, scratch: Path, cwd: str) -> Path:
        parts = PurePosixPath(cwd).parts[1:]
        base = scratch
        if parts[:1] == ("workspace",) and self._workspace is not None:
            base, parts = self._workspace, parts[1:]
        directory = base.joinpath(*parts)
        try:
            resolved = directory.resolve(strict=True)
        except OSError as error:
            raise SandboxExecutionError("the requested working directory does not exist") from error
        if not resolved.is_dir() or not resolved.is_relative_to(base.resolve()):
            raise SandboxExecutionError("the requested working directory is invalid")
        return resolved

    def _environment(self, scratch: Path, request: ExecutionRequest) -> dict[str, str]:
        environment = {"PATH": _DEFAULT_PATH, "TMPDIR": f"{scratch}/"}
        environment.update(request.environment)
        return environment

    def _executable(self, argv0: str, environment: dict[str, str]) -> str:
        if "/" in argv0:
            if not PurePosixPath(argv0).is_absolute():
                raise SandboxExecutionError(
                    "the Seatbelt backend requires an absolute executable or a PATH name"
                )
            candidates = [Path(argv0)]
        else:
            candidates = [
                Path(directory) / argv0
                for directory in environment["PATH"].split(":")
                if directory.startswith("/")
            ]
        for candidate in candidates:
            if candidate.is_file() and os.access(candidate, os.X_OK):
                real = candidate.resolve()
                if any(real.is_relative_to(path) for path in self._read_only_paths):
                    return str(candidate)
                raise SandboxExecutionError(
                    f"executable {argv0!r} lies outside the read-only paths, so Seatbelt "
                    "denies executing it"
                )
        raise SandboxExecutionError(f"executable {argv0!r} was not found")

    @override
    async def create_boundary(self, creation: BoundaryCreationRequest, /) -> Boundary:
        request = creation.execution
        sandbox_id = creation.sandbox_id
        execution_id = creation.execution_id
        register = creation.register
        state = self._require_state()
        boundary = Boundary(
            uuid.uuid4().hex, f"isolattice-{execution_id}", sandbox_id, execution_id
        )
        scratch = state / f"x-{execution_id}"
        allocated = False

        def allocate() -> None:
            nonlocal allocated
            scratch.mkdir(mode=0o700)
            allocated = True
            self._working_directory(scratch, request.cwd)
            environment = self._environment(scratch, request)
            self._executable(request.argv[0], environment)

        outcome = await settle(asyncio.create_task(asyncio.to_thread(allocate)))
        if allocated:
            self._executions[boundary.boundary_id] = _Execution(scratch)
            register(boundary)
        raise_combined(
            "Seatbelt boundary allocation failed or was cancelled",
            outcome.error,
            outcome.interrupted,
        )
        return boundary

    @override
    async def start_boundary(self, start: BoundaryStartRequest, /) -> asyncio.subprocess.Process:
        boundary = start.boundary
        request = start.execution
        state = self._require_state()
        execution = self._executions.get(boundary.boundary_id)
        if execution is None:
            raise SandboxBackendError("the boundary is not owned by this Seatbelt session")
        boundary.start_requested = True
        scratch = execution.scratch
        cwd = await asyncio.to_thread(self._working_directory, scratch, request.cwd)
        environment = self._environment(scratch, request)
        executable = await asyncio.to_thread(self._executable, request.argv[0], environment)
        writable = [str(scratch)] + ([] if self._workspace is None else [str(self._workspace)])
        message = await _launch(
            self._helper_interpreter,
            {
                "probe": False,
                "profile": _profile(self._read_only_paths, writable),
                "executable": executable,
                "argv": list(request.argv),
                "environment": environment,
                "cwd": str(cwd),
            },
            state,
            execution,
            self._startup_timeout,
            stdin=asyncio.subprocess.PIPE
            if request.stdin is not None
            else asyncio.subprocess.DEVNULL,
        )
        if message:
            raise SandboxExecutionError(message)
        process = execution.process
        if process is None:
            raise SandboxBackendError("the macOS launcher did not start")
        return process

    @override
    async def workload_exited(self, boundary: Boundary) -> None:
        # Process creation is denied, so no descendant can hold the output pipes.
        return

    @override
    async def exit_code(self, query: ExitCodeRequest, /) -> int:
        client_exit_code = query.client_exit_code
        return client_exit_code

    @override
    async def terminate(self, termination: BoundaryTerminationRequest, /) -> TerminationReport:
        boundary = termination.boundary
        policy = termination.policy
        force_requested = termination.force_requested
        execution = self._executions.get(boundary.boundary_id)
        if execution is None:
            raise SandboxBackendError("the boundary is not owned by this Seatbelt session")
        driver = _SeatbeltDriver(boundary, execution)
        report = await terminate_boundary(
            DriverTerminationRequest(
                driver, policy, force_requested, progress=boundary.termination_progress
            )
        )
        del self._executions[boundary.boundary_id]
        notes = list(report.notes)
        if driver.orphaned:
            notes.append("the launcher had exited; the workload was found by PID and start time")
        if driver.killed:
            notes.append("the workload was killed with SIGKILL")
        return TerminationReport(
            boundary_id=report.boundary_id,
            attempts=report.attempts,
            observations=report.observations,
            state=report.state,
            resources_released=report.resources_released,
            notes=tuple(notes),
        )

    @override
    async def close(self) -> None:
        failures: list[str] = []
        if self._executions:
            raise SandboxBackendError(
                f"{len(self._executions)} execution boundaries were not terminated"
            )
        if self._state is not None:
            try:
                await asyncio.to_thread(remove_tree, self._state)
                self._state = None
                self._workspace = None
            except OSError as error:
                failures.append(f"state directory removal failed: {type(error).__name__}")
        if failures:
            raise SandboxBackendError("; ".join(failures))

    def _require_workspace(self) -> Path:
        if self._workspace is None:
            raise SandboxCapabilityError("this instance has no workspace")
        return self._workspace

    @override
    async def export_workspace(self, request: WorkspaceExportRequest, /) -> None:
        if not isinstance(request, WorkspaceExportRequest):
            raise TypeError("request must be a WorkspaceExportRequest")
        destination = request.destination
        await export_tree(self._require_workspace(), destination)

    @override
    async def import_workspace(self, request: WorkspaceImportRequest, /) -> None:
        if not isinstance(request, WorkspaceImportRequest):
            raise TypeError("request must be a WorkspaceImportRequest")
        source = request.source
        await import_tree(self._require_workspace(), source)


class _SeatbeltDriver(TerminationDriver):
    signal_releases = False

    def __init__(self, boundary: Boundary, execution: _Execution) -> None:
        self.boundary_id = boundary.boundary_id
        self.start_requested = boundary.start_requested
        self._execution = execution
        self._removed = False
        self.orphaned = False
        self.killed = False

    def _launcher_running(self) -> bool:
        process = self._execution.process
        return process is not None and process.returncode is None

    @override
    async def observe(self) -> Observation:
        if self._removed:
            return Observation(BoundaryState.ABSENT)
        if self._launcher_running():
            return Observation(BoundaryState.RUNNING)
        identity = self._execution.identity
        if identity is not None and await asyncio.to_thread(identity.alive):
            self.orphaned = True
            return Observation(BoundaryState.RUNNING, detail="the launcher exited first")
        if self._execution.process is None and not self.start_requested:
            return Observation(BoundaryState.CREATED)
        return Observation(BoundaryState.EXITED)

    @override
    async def signal(self, request: TerminationSignalRequest, /) -> None:
        if not isinstance(request, TerminationSignalRequest):
            raise TypeError("request must be a TerminationSignalRequest")
        force = request.force
        if sys.platform != "darwin":
            raise SandboxBackendError("the Seatbelt backend requires macOS")
        else:
            process = self._execution.process
            if process is not None and process.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    process.send_signal(signal.SIGUSR1 if force else signal.SIGTERM)
            elif self._execution.identity is not None:
                number = signal.SIGKILL if force else signal.SIGTERM
                await asyncio.to_thread(self._execution.identity.signal, number)
        if force:
            self.killed = True

    @override
    async def remove(self) -> None:
        self._execution.close_lifeline()
        try:
            await asyncio.to_thread(remove_tree, self._execution.scratch)
        except OSError as error:
            raise SandboxBackendError(
                f"the execution directory could not be removed: {type(error).__name__}"
            ) from error
        self._removed = True

    @override
    async def exists(self) -> bool:
        return not self._removed or await asyncio.to_thread(self._execution.scratch.exists)
