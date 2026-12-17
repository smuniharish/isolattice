"""Explicit Docker Engine API execution with inspected and kernel-verified isolation."""

from __future__ import annotations

import asyncio
import hashlib
import io
import os
import re
import shutil
import tarfile
import tempfile
import time
from dataclasses import dataclass, replace
from decimal import Decimal
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, override

from .._async import raise_combined, raise_with_cleanup, settle
from ..backend import (
    Backend,
    BackendSession,
    Boundary,
    BoundaryCreationRequest,
    BoundarySnapshotRequest,
    BoundaryStartRequest,
    BoundaryTerminationRequest,
    ExitCodeRequest,
    PreparationRequest,
    RecoverablePreparationRequest,
    RecoverableReconciliationRequest,
    RecoveryContext,
    RecoveryResource,
    RootImportRequest,
    WorkspaceExportRequest,
    WorkspaceImportRequest,
    _cleanup_failed_preparation,
    _recovery_backend,
)
from ..commands import CommandRequest, CommandRunner, SubprocessRunner
from ..errors import (
    SandboxArtifactError,
    SandboxBackendError,
    SandboxCapabilityError,
    SandboxError,
    SandboxExecutionError,
    TerminationVerificationError,
)
from ..models import (
    BackendReport,
    Capability,
    CapabilityEvidence,
    CapabilityState,
    ExecutionRequest,
    NetworkAccess,
    SandboxPolicy,
    TerminationReport,
    _positive_number,
)
from ..termination import (
    BoundaryState,
    DriverTerminationRequest,
    Observation,
    TerminationDriver,
    TerminationSignalRequest,
    _require_terminated,
    terminate_boundary,
)
from . import _bootstrap
from ._cli import (
    CommandError,
    json_object,
    mapping,
    raise_unknown_allocation,
    reap_client,
    reconcilable_id,
    run_command,
    string_list,
    transfer_command,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping

_PRODUCT = "Docker"
_ID = re.compile(r"[0-9a-f]{64}\Z")
_OWNER_LABEL = "io.isolattice.sandbox"
_EXECUTION_LABEL = "io.isolattice.execution"
_ALLOCATION_LABEL = "io.isolattice.allocation"
_USER = 65534
_NO_NEW_PRIVILEGES = frozenset({"no-new-privileges", "no-new-privileges:true"})
# Podman's Docker-compatible API injects this marker into every container environment.
_PODMAN_MARKER = "container=podman"
_EXIT_SETTLE_SECONDS = 5.0
_EXIT_SETTLE_INTERVAL = 0.05
_WORKSPACE = "/workspace"
# Execution-label value of the never-started container that moves workspace archives.
_TRANSFER = "workspace"
_MAX_TRANSFER_BYTES = 16 * 1024**3


_DEFAULT_RUNNER = SubprocessRunner()


@dataclass(frozen=True, slots=True)
class _Engine:
    executable: str
    host: str
    command_timeout: float
    image_id: str
    image_environment: tuple[str, ...]
    rootless: bool
    cgroup_v2: bool
    server: str
    runner: CommandRunner = _DEFAULT_RUNNER
    transfer_timeout: float = 300.0
    daemon_id: str | None = None

    def command(self, *args: str) -> tuple[str, ...]:
        return (self.executable, f"--host={self.host}", *args)

    @property
    def podman(self) -> bool:
        return self.server.startswith("Podman Engine")


async def _invoke(
    engine: _Engine,
    operation: str,
    *args: str,
    accepted: tuple[int, ...] = (0,),
    stdin: bytes | None = None,
    timeout: float | None = None,  # noqa: ASYNC109 - bounds a client command
) -> tuple[bytes, int]:
    result = await run_command(
        engine.runner,
        engine.command(*args),
        product=_PRODUCT,
        operation=operation,
        timeout=engine.command_timeout if timeout is None else timeout,
        accepted=accepted,
        stdin=stdin,
    )
    return result.stdout, result.returncode


def _identifier(value: object, context: str) -> str:
    if isinstance(value, str):
        value = value.removeprefix("sha256:")
    if not isinstance(value, str) or _ID.fullmatch(value) is None:
        raise SandboxBackendError(f"Docker {context} did not return a full immutable ID")
    return value


def _cpu_quota(cores: float) -> int:
    exact = Decimal(str(cores)) * 100000
    if exact != exact.to_integral_value() or not 1000 <= exact < 2**63:
        raise SandboxCapabilityError(
            "Docker CPU budget must be exactly representable in 100 ms periods "
            "with a quota between 1000 and 2^63-1 microseconds"
        )
    return int(exact)


@dataclass(frozen=True, slots=True)
class _Limits:
    memory_bytes: int | None = None
    cpu_quota: int | None = None
    process_limit: int | None = None

    @classmethod
    def from_policy(cls, policy: SandboxPolicy) -> _Limits:
        memory = policy.memory_bytes
        if memory is not None and not 6 * 1024 * 1024 <= memory < 2**63:
            raise SandboxCapabilityError("Docker memory budget must be 6 MiB to 2^63-1")
        if policy.process_limit is not None and policy.process_limit >= 2**63:
            raise SandboxCapabilityError("Docker process budget must be less than 2^63")
        quota = _cpu_quota(policy.cpu_cores) if policy.cpu_cores is not None else None
        return cls(memory, quota, policy.process_limit)

    def arguments(self) -> tuple[str, ...]:
        args: list[str] = []
        if self.memory_bytes is not None:
            args.extend(
                ("--memory", str(self.memory_bytes), "--memory-swap", str(self.memory_bytes))
            )
        if self.cpu_quota is not None:
            args.extend(("--cpu-period", "100000", "--cpu-quota", str(self.cpu_quota)))
        if self.process_limit is not None:
            args.extend(("--pids-limit", str(self.process_limit)))
        return tuple(args)

    def checks(self) -> _bootstrap.KernelChecks:
        return _bootstrap.KernelChecks(
            uid=_USER,
            gid=_USER,
            memory_bytes=self.memory_bytes,
            cpu_quota=self.cpu_quota,
            process_limit=self.process_limit,
        )


def _can_pause(engine: _Engine) -> bool:
    # Rootless engines can freeze a container only through the cgroup v2 freezer.
    return engine.cgroup_v2 or not engine.rootless


def _pause_evidence(available: bool, engine: _Engine | None) -> CapabilityEvidence:
    if not available or engine is None:
        return CapabilityEvidence(
            CapabilityState.UNSUPPORTED, "engine identity has not been established"
        )
    if not _can_pause(engine):
        return CapabilityEvidence(
            CapabilityState.UNSUPPORTED, "a rootless engine needs cgroup v2 to freeze a container"
        )
    return CapabilityEvidence(
        CapabilityState.SUPPORTED,
        "the container cgroup is frozen and the paused state is inspected; a paused "
        "container is resumed before termination",
    )


def _workspace_evidence(
    available: bool, engine: _Engine | None, *, snapshots: bool
) -> CapabilityEvidence:
    unsupported = CapabilityState.UNSUPPORTED
    if not available or engine is None:
        return CapabilityEvidence(unsupported, "engine identity has not been established")
    if engine.podman:
        return CapabilityEvidence(
            unsupported,
            "not qualified on Podman's Docker-compatible API; use the native Podman backend",
        )
    if not snapshots:
        return CapabilityEvidence(
            CapabilityState.SUPPORTED,
            f"owned local volume mounted at {_WORKSPACE} without image copy-up, owned by "
            "the workload UID and removed when the instance closes",
        )
    workspace = (
        "cold workspace export and import through a never-started owned helper "
        "container, with imported ownership and modes normalized"
    )
    if not _can_pause(engine):
        return CapabilityEvidence(
            CapabilityState.LIMITED,
            f"{workspace}; root-filesystem snapshots need the cgroup freezer, which a "
            "rootless engine has only with cgroup v2",
        )
    return CapabilityEvidence(
        CapabilityState.SUPPORTED,
        f"{workspace}, and pause-consistent root-filesystem exports restored as owned images",
    )


def _report(
    available: bool, error: str | None = None, *, engine: _Engine | None = None
) -> BackendReport:
    limited = CapabilityState.LIMITED if available else CapabilityState.UNSUPPORTED
    cgroup = available and engine is not None and engine.cgroup_v2
    unsupported = CapabilityState.UNSUPPORTED
    capabilities = {
        Capability.FILESYSTEM_ISOLATION: CapabilityEvidence(
            limited,
            "read-only image root (unless a writable root is requested) without bind mounts "
            "or volumes other than the owned workspace; engines may add writable tmpfs "
            "mounts such as /dev/shm (and /tmp and /var/tmp on Podman)",
        ),
        Capability.NETWORK_ISOLATION: CapabilityEvidence(
            limited, "engine network mode none; only a loopback interface is created"
        ),
        Capability.NETWORK_ALLOWLIST: CapabilityEvidence(
            CapabilityState.UNSUPPORTED,
            "network mode none has no egress filtering; an allowlist cannot be enforced",
        ),
        Capability.PROCESS_ISOLATION: CapabilityEvidence(
            limited,
            "private PID namespace; zero capabilities, no-new-privileges, seccomp filter mode "
            "and the unprivileged UID are read from /proc/self/status before exec",
        ),
        Capability.VERIFIED_TERMINATION: CapabilityEvidence(
            limited, "engine-reported container state and owned container removal"
        ),
        Capability.ENVIRONMENT_ISOLATION: CapabilityEvidence(
            limited,
            "the image environment is retained because the Docker API cannot unset it; "
            "the inspected environment must equal image plus requested values",
        ),
        Capability.RESOURCE_LIMITS: CapabilityEvidence(
            limited if cgroup else unsupported,
            "per-execution cgroup v2 limits verified from inside the workload cgroup",
        ),
        Capability.SNAPSHOTS: _workspace_evidence(available, engine, snapshots=True),
        Capability.CHECKPOINTS: CapabilityEvidence(unsupported, "not implemented for Docker"),
        Capability.INSTANCE_LIMITS: CapabilityEvidence(
            unsupported, "Docker has no aggregate cgroup shared by several containers"
        ),
        Capability.DISK_LIMIT: CapabilityEvidence(
            limited,
            "size-capped tmpfs at /tmp is inspected, but engines may add other writable "
            "tmpfs mounts that only the memory limit bounds",
        ),
        Capability.WORKSPACE: _workspace_evidence(available, engine, snapshots=False),
        Capability.PAUSE: _pause_evidence(available, engine),
        Capability.BIND_MOUNTS: CapabilityEvidence(
            CapabilityState.UNSUPPORTED, "host bind mounts are not implemented for Docker"
        ),
        Capability.RESOURCE_MONITORING: CapabilityEvidence(
            CapabilityState.UNSUPPORTED, "resource usage is not read from the Docker API"
        ),
    }
    for capability, detail in (
        (Capability.MEMORY_LIMIT, "cgroup memory.max with swap disabled"),
        (Capability.CPU_LIMIT, "cgroup cpu.max bandwidth quota over 100 ms periods"),
        (Capability.PROCESS_LIMIT, "cgroup pids.max counts descendant tasks and threads"),
    ):
        capabilities[capability] = CapabilityEvidence(
            CapabilityState.SUPPORTED if cgroup else unsupported,
            f"{detail}; read from the workload cgroup before exec, failing closed"
            if cgroup
            else "requires an engine reporting cgroup v2",
        )
    return BackendReport(
        name="docker",
        available=available,
        capabilities=capabilities,
        limitations=(
            "Containers share the host kernel; kernel or engine exploits are out of scope.",
            "Each execution uses a separate container; only the owned workspace volume "
            "persists between executions.",
            "The engine, image, host kernel and configured endpoint are trusted.",
            "The image must provide a POSIX /bin/sh for the verifying prelude.",
            "Environment values and command arguments are visible to the engine owner.",
            f"Docker API served by {engine.server}; "
            f"{'rootless' if engine.rootless else 'rootful'} engine."
            if engine is not None
            else "Engine identity has not been established.",
        ),
        error=error,
    )


def _environment_file(environment: Mapping[str, str]) -> Path | None:
    if not environment:
        return None
    path: Path | None = None
    try:
        descriptor, name = tempfile.mkstemp(prefix="isolattice-env-", text=False)
        path = Path(name)
        with os.fdopen(descriptor, "wb") as file:
            for key, value in environment.items():
                file.write(f"{key}={value}\n".encode())
    except OSError as error:
        if path is not None:
            try:
                path.unlink()
            except OSError as cleanup:
                raise BaseExceptionGroup(
                    "environment file creation and cleanup failed",
                    [
                        SandboxBackendError("could not write Docker environment file"),
                        SandboxBackendError(f"could not remove environment file: {cleanup}"),
                    ],
                ) from error
        raise SandboxBackendError("could not write Docker environment file") from error
    return path


def _root_entry() -> tarfile.TarInfo:
    root = tarfile.TarInfo("workspace")
    root.type = tarfile.DIRTYPE
    root.mode = 0o755
    root.uid = root.gid = _USER
    root.mtime = int(time.time())
    return root


def _seed_archive() -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:", format=tarfile.PAX_FORMAT) as bundle:
        bundle.addfile(_root_entry())
    return buffer.getvalue()


def _workspace_owner(archive: bytes) -> tuple[int, int] | None:
    """Return the owner of the exported workspace root, or ``None`` if it is not first."""
    try:
        with tarfile.open(fileobj=io.BytesIO(archive), mode="r:") as bundle:
            member = bundle.next()
    except tarfile.TarError as error:
        raise SandboxBackendError("Docker returned an invalid workspace archive") from error
    if member is None or member.name != "workspace" or not member.isdir():
        return None
    return member.uid, member.gid


def _confined(name: str) -> bool:
    path = PurePosixPath(name)
    return not (path.is_absolute() or ".." in path.parts or "\\" in name)


def _prefix_workspace(source: Path, destination: Path) -> None:
    """Rewrite a validated workspace archive for extraction at the container root.

    Every member is owned by the workload user without set-ID or sticky bits, and
    PAX headers are dropped so a stale ``path`` header cannot override the new name.
    """
    try:
        with (
            tarfile.open(source, mode="r:") as original,
            tarfile.open(destination, mode="x:", format=tarfile.PAX_FORMAT) as staged,
        ):
            staged.addfile(_root_entry())
            for member in original:
                name = PurePosixPath(member.name).as_posix()
                if name == ".":
                    continue
                if not (member.isreg() or member.isdir() or member.issym() or member.islnk()):
                    raise SandboxArtifactError(
                        f"workspace archive member {member.name!r} is a special file"
                    )
                if not _confined(member.name) or (
                    member.islnk() and not _confined(member.linkname)
                ):
                    raise SandboxArtifactError(
                        f"workspace archive member {member.name!r} is absolute or traversing"
                    )
                linkname = member.linkname
                if member.islnk():
                    linkname = f"workspace/{PurePosixPath(linkname).as_posix()}"
                entry = member.replace(
                    name=f"workspace/{name}",
                    linkname=linkname,
                    uid=_USER,
                    gid=_USER,
                    uname="",
                    gname="",
                    mode=member.mode & 0o777,
                    deep=False,
                )
                entry.pax_headers = {}
                staged.addfile(entry, original.extractfile(member) if member.isreg() else None)
    except (tarfile.TarError, OSError) as error:
        raise SandboxBackendError("could not stage the workspace archive for Docker") from error


def _strip_workspace(exported: Path, destination: Path) -> None:
    """Rewrite ``docker cp`` output so member names are relative to the workspace."""
    try:
        with (
            tarfile.open(exported, mode="r:") as original,
            tarfile.open(destination, mode="x:", format=tarfile.PAX_FORMAT) as archive,
        ):
            for member in original:
                parts = PurePosixPath(member.name).parts
                if not parts or parts[0] != "workspace" or not _confined(member.name):
                    raise SandboxBackendError("Docker exported a member outside the workspace")
                if len(parts) == 1:
                    continue
                linkname = member.linkname
                if member.islnk():
                    link = PurePosixPath(linkname).parts
                    if len(link) < 2 or link[0] != "workspace" or not _confined(linkname):
                        raise SandboxBackendError(
                            "Docker exported a hard link outside the workspace"
                        )
                    linkname = PurePosixPath(*link[1:]).as_posix()
                entry = member.replace(
                    name=PurePosixPath(*parts[1:]).as_posix(),
                    linkname=linkname,
                    uname="",
                    gname="",
                    deep=False,
                )
                entry.pax_headers = {}
                archive.addfile(entry, original.extractfile(member) if member.isreg() else None)
    except (tarfile.TarError, OSError) as error:
        raise SandboxBackendError("Docker returned an invalid workspace archive") from error


@dataclass(frozen=True, slots=True)
class DockerBackendConfiguration:
    """Settings for one explicit Docker API endpoint.

    ``host`` is passed to the Docker CLI as ``--host`` (for example
    ``unix:///run/user/1000/docker.sock`` or ``npipe:////./pipe/docker_engine``),
    so ambient ``DOCKER_HOST`` and CLI contexts are never consulted. ``image`` must
    already be present on the engine. A rootful engine is refused unless
    ``allow_rootful`` is true. ``runner`` replaces the subprocess runner that
    starts the Docker CLI.
    """

    host: str
    image: str
    executable: str | None = None
    command_timeout: float = 15.0
    allow_rootful: bool = False
    runner: CommandRunner | None = None
    transfer_timeout: float = 300.0

    def __post_init__(self) -> None:
        for name, value in (("host", self.host), ("image", self.image)):
            if not isinstance(value, str) or not value or value.startswith("-") or "\0" in value:
                raise ValueError(f"{name} must be a nonempty explicit value")
        if self.executable is not None and (
            not isinstance(self.executable, str) or not self.executable
        ):
            raise ValueError("executable must be a nonempty path or command")
        _positive_number(self.command_timeout, "command_timeout")
        _positive_number(self.transfer_timeout, "transfer_timeout")
        if type(self.allow_rootful) is not bool:
            raise TypeError("allow_rootful must be a bool")
        if self.runner is not None and not isinstance(self.runner, CommandRunner):
            raise TypeError("runner must be a CommandRunner")


class DockerBackend(Backend):
    """Use one explicit Docker API endpoint; rootful engines require explicit opt-in."""

    def __init__(self, configuration: DockerBackendConfiguration, /) -> None:
        if not isinstance(configuration, DockerBackendConfiguration):
            raise TypeError("configuration must be a DockerBackendConfiguration")
        self._host = configuration.host
        self._image = configuration.image
        self._executable = configuration.executable
        self._command_timeout = configuration.command_timeout
        self._transfer_timeout = configuration.transfer_timeout
        self._allow_rootful = configuration.allow_rootful
        self._runner = configuration.runner or _DEFAULT_RUNNER

    async def _probe(self) -> _Engine:
        executable = self._executable or shutil.which("docker")
        if executable is None:
            raise SandboxBackendError("Docker executable was not found")
        provisional = _Engine(
            executable, self._host, self._command_timeout, "", (), True, False, "", self._runner
        )
        stdout, _ = await _invoke(
            provisional, "server discovery", "version", "--format", "{{json .Server}}"
        )
        server = json_object(stdout, _PRODUCT, "server discovery")
        components = server.get("Components")
        names = [
            f"{item.get('Name')} {item.get('Version')}"
            for item in (components if isinstance(components, list) else [])
            if isinstance(item, dict) and isinstance(item.get("Name"), str)
        ]
        identity = next((name for name in names if name.startswith("Podman Engine")), None)
        if identity is None:
            version = server.get("Version")
            if not isinstance(version, str):
                raise SandboxBackendError("Docker did not report its server version")
            identity = f"Docker Engine {version}"
        stdout, _ = await _invoke(
            provisional, "security discovery", "info", "--format", "{{json .}}"
        )
        info = json_object(stdout, _PRODUCT, "security discovery")
        daemon_id = info.get("ID")
        if not isinstance(daemon_id, str) or not daemon_id or identity.startswith("Podman Engine"):
            daemon_id = None
        options = string_list(info.get("SecurityOptions"))
        if options is None:
            raise SandboxBackendError("Docker did not report valid security options")
        names_only = {option.split(",", 1)[0] for option in options}
        rootless = "name=rootless" in names_only
        if not rootless and not self._allow_rootful:
            raise SandboxCapabilityError(
                "the explicitly configured Docker endpoint is not rootless; "
                "pass allow_rootful=True to accept a rootful engine"
            )
        if "name=seccomp" not in names_only:
            raise SandboxCapabilityError("the configured Docker engine does not report seccomp")
        stdout, _ = await _invoke(
            provisional,
            "local image discovery",
            "image",
            "inspect",
            "--format",
            "{{json .}}",
            "--",
            self._image,
        )
        image = json_object(stdout, _PRODUCT, "local image discovery")
        image_id = _identifier(image.get("Id"), "image discovery")
        config = mapping(image.get("Config"), _PRODUCT, "image config")
        environment = string_list(config.get("Env"))
        if environment is None:
            raise SandboxBackendError("Docker returned an invalid image environment")
        return _Engine(
            executable,
            self._host,
            self._command_timeout,
            image_id,
            tuple(environment),
            rootless,
            info.get("CgroupVersion") == "2",
            identity,
            self._runner,
            self._transfer_timeout,
            daemon_id,
        )

    @override
    async def discover(self) -> BackendReport:
        try:
            engine = await self._probe()
        except (SandboxBackendError, SandboxCapabilityError) as error:
            return _report(False, str(error))
        return _report(True, engine=engine)

    @override
    async def prepare(self, preparation: PreparationRequest, /) -> BackendSession:
        policy = preparation.policy
        sandbox_id = preparation.sandbox_id
        return await self._prepare(policy, sandbox_id, None)

    @override
    async def prepare_recoverable(
        self, preparation: RecoverablePreparationRequest, /
    ) -> BackendSession:
        policy = preparation.policy
        sandbox_id = preparation.sandbox_id
        recovery = preparation.recovery
        return await self._prepare(policy, sandbox_id, recovery)

    async def _prepare(
        self, policy: SandboxPolicy, sandbox_id: str, recovery: RecoveryContext | None
    ) -> BackendSession:
        if policy.network is not NetworkAccess.NONE:
            raise SandboxCapabilityError("only disabled networking is implemented")
        if policy.workspace_bytes is not None:
            raise SandboxCapabilityError("Docker workspace volumes cannot be capped")
        if Capability.DISK_LIMIT in policy.required_capabilities and (
            policy.workspace or not policy.read_only_root
        ):
            raise SandboxCapabilityError(
                "DISK_LIMIT cannot be required with a workspace or a writable root: Docker "
                "volumes and container layers have no quota"
            )
        if policy.instance_budget is not None:
            raise SandboxCapabilityError("Docker instance budgets are not implemented")
        limits = _Limits.from_policy(policy)
        budgets = {
            Capability.MEMORY_LIMIT: limits.memory_bytes,
            Capability.CPU_LIMIT: limits.cpu_quota,
            Capability.PROCESS_LIMIT: limits.process_limit,
        }
        for capability in policy.required_capabilities:
            if capability in budgets and budgets[capability] is None:
                raise SandboxCapabilityError(
                    f"required capability {capability.value} needs an explicit budget"
                )
        engine = await self._probe()
        report = _report(True, engine=engine)
        for capability in policy.required_capabilities:
            evidence = report.capabilities[capability]
            if evidence.state is not CapabilityState.SUPPORTED:
                raise SandboxCapabilityError(
                    f"required capability {capability.value} is {evidence.state.value}: "
                    f"{evidence.detail}"
                )
        if any(value is not None for value in budgets.values()) and not engine.cgroup_v2:
            raise SandboxCapabilityError("Docker resource limits require cgroup v2")
        if policy.scratch_inodes is not None and engine.podman:
            raise SandboxCapabilityError(
                "Podman's Docker-compatible API cannot cap the scratch tmpfs inode count"
            )
        session = _DockerSession(
            engine,
            limits,
            policy.scratch_bytes,
            policy.scratch_inodes,
            sandbox_id=reconcilable_id(sandbox_id),
            read_only_root=policy.read_only_root,
            recovery=recovery,
        )
        if recovery is not None:
            await recovery.record_resource(
                RecoveryResource("docker-engine", self._endpoint_fingerprint(), engine.daemon_id)
            )
        if (policy.workspace or not policy.read_only_root) and engine.podman:
            raise SandboxCapabilityError(_workspace_evidence(True, engine, snapshots=False).detail)
        if policy.workspace:
            try:
                await session._allocate_workspace()
            except BaseException as error:
                await _cleanup_failed_preparation(
                    session, error, "Docker workspace allocation and cleanup failed"
                )
        return session

    def _endpoint_fingerprint(self) -> str:
        return hashlib.sha256(self._host.encode()).hexdigest()

    @override
    async def reconcile_recoverable(
        self, reconciliation: RecoverableReconciliationRequest, /
    ) -> tuple[TerminationReport, ...]:
        sandbox_id = reconciliation.sandbox_id
        policy = reconciliation.policy
        recovery = reconciliation.recovery
        sandbox_id = reconcilable_id(sandbox_id)
        if recovery is None or recovery.backend != _recovery_backend(self):
            raise TerminationVerificationError("Docker recovery evidence is incomplete")
        if not recovery.ready:
            if recovery.boundaries:
                raise TerminationVerificationError("Docker recovery evidence is inconsistent")
            if all(item.kind == "docker-engine" for item in recovery.resources):
                # Every allocation is preceded by a journaled intent, so none was requested.
                return ()
        identities = [item for item in recovery.resources if item.kind == "docker-engine"]
        if (
            len(identities) != 1
            or identities[0].name != self._endpoint_fingerprint()
            or not identities[0].identifier
            or identities[0].owner_id is not None
        ):
            raise TerminationVerificationError("Docker engine identity is incomplete")
        engine = await self._probe()
        if engine.daemon_id != identities[0].identifier:
            raise TerminationVerificationError("Docker engine identity does not match")
        session = _DockerSession(engine, _Limits(), None, sandbox_id=sandbox_id)
        volume_name = f"isolattice-{sandbox_id}-workspace"
        volume_intent = has_volume = False
        for item in recovery.resources:
            if item.kind == "docker-engine":
                continue
            if (
                item.kind in ("volume-intent", "volume")
                and item.name == volume_name
                and item.identifier is None
                and item.owner_id is None
            ):
                if item.kind == "volume":
                    has_volume = True
                else:
                    volume_intent = True
                continue
            raise TerminationVerificationError("Docker instance resource identity is ambiguous")
        if volume_intent and not has_volume:
            raise TerminationVerificationError(
                "Docker workspace allocation remains uncertain without its original identity"
            )
        session._volume = volume_name
        if await session._owned_volume():
            raise TerminationVerificationError(
                "Docker cannot verify the original identity of the workspace volume"
            )
        stdout, _ = await _invoke(
            engine,
            "owned volume recovery listing",
            "volume",
            "ls",
            "--filter",
            f"label={_OWNER_LABEL}={sandbox_id}",
            "--format",
            "{{.Name}}",
        )
        if stdout.strip():
            raise TerminationVerificationError("Docker found an unrecorded owned volume")
        if await session._owned_images():
            raise TerminationVerificationError("Docker found an unrecorded owned image")

        boundaries: dict[str, Boundary] = {}
        for item in recovery.boundaries:
            if (
                item.kind != "container"
                or item.name != f"isolattice-{sandbox_id}-{item.execution_id}"
                or not isinstance(item.identifier, str)
                or _ID.fullmatch(item.identifier) is None
                or item.identifier in boundaries
            ):
                raise TerminationVerificationError("Docker boundary identity is incomplete")
            reconcilable_id(item.execution_id)
            boundaries[item.identifier] = Boundary(
                item.identifier, item.name, sandbox_id, item.execution_id, start_requested=True
            )
        found: set[str] = set()
        for selector in (f"label={_OWNER_LABEL}={sandbox_id}", f"name=^/?isolattice-{sandbox_id}-"):
            stdout, _ = await _invoke(
                engine,
                "owned container recovery listing",
                "ps",
                "--all",
                "--no-trunc",
                "--filter",
                selector,
                "--format",
                "{{.ID}}",
            )
            found.update(
                _identifier(line, "owned container recovery listing")
                for line in stdout.decode("ascii", "replace").split()
            )
        if not found.issubset(boundaries):
            raise TerminationVerificationError("Docker found an unrecorded container")
        for identifier in found:
            boundary = boundaries[identifier]
            data = await session._inspect(boundary)
            if data.get("Name") not in (boundary.name, f"/{boundary.name}"):
                raise TerminationVerificationError("Docker container name changed")
        reports: list[TerminationReport] = []
        for boundary in boundaries.values():
            report = await session.terminate(
                BoundaryTerminationRequest(boundary, policy, asyncio.Event())
            )
            reports.append(_require_terminated(report, boundary.boundary_id))
        return tuple(reports)


class _DockerSession(BackendSession):
    backend_name = "docker"

    def __init__(
        self,
        engine: _Engine,
        limits: _Limits,
        scratch_bytes: int | None,
        scratch_inodes: int | None = None,
        *,
        sandbox_id: str | None = None,
        read_only_root: bool = True,
        recovery: RecoveryContext | None = None,
    ) -> None:
        self._engine = engine
        self._limits = limits
        self._scratch_bytes = scratch_bytes
        self._scratch_inodes = scratch_inodes
        self._sandbox_id = sandbox_id
        self._read_only_root = read_only_root
        self._recovery = recovery
        self._image_id = engine.image_id
        self._image_environment = engine.image_environment
        self._volume: str | None = None
        self._volume_pending = False
        self._volume_ready = False
        self._helper_pending = False
        self._helper_ids: set[str] = set()
        self._helper_intent_recorded = False
        self._import_attempted = False
        self._import_pending = False
        self._imported_image_id: str | None = None
        self._closed = False
        self._paused: set[str] = set()

    @override
    def recovery_boundary_kind(self) -> str:
        return "container"

    @property
    @override
    def workspace_path(self) -> str | None:
        return _WORKSPACE if self._volume_ready else None

    @override
    async def create_boundary(self, creation: BoundaryCreationRequest, /) -> Boundary:
        request = creation.execution
        sandbox_id = creation.sandbox_id
        execution_id = creation.execution_id
        register = creation.register
        name = f"isolattice-{sandbox_id}-{execution_id}"
        env_file = _environment_file(request.environment)
        boundary: Boundary | None = None
        failure: BaseException | None = None
        try:
            command = _bootstrap.command(self._limits.checks(), request.argv, execution_id)
            args = [
                "create",
                "--name",
                name,
                "--label",
                f"{_OWNER_LABEL}={sandbox_id}",
                "--label",
                f"{_EXECUTION_LABEL}={execution_id}",
                "--network",
                "none",
                "--read-only" if self._read_only_root else "--read-only=false",
                "--cap-drop",
                "ALL",
                "--security-opt",
                "no-new-privileges",
                "--user",
                f"{_USER}:{_USER}",
                "--ipc",
                "private",
                "--cgroupns",
                "private",
                "--log-driver",
                "none",
                "--restart",
                "no",
                "--no-healthcheck",
                "--pull",
                "never",
                "--workdir",
                request.cwd,
                "--entrypoint",
                command[0],
                *self._limits.arguments(),
            ]
            if self._scratch_bytes is not None:
                inodes = (
                    f",nr_inodes={self._scratch_inodes}" if self._scratch_inodes is not None else ""
                )
                args.extend(
                    (
                        "--tmpfs",
                        f"/tmp:rw,size={self._scratch_bytes}{inodes},mode=1777,nosuid,nodev",
                    )
                )
            if self._volume_ready:
                args.extend(("--mount", self._workspace_mount()))
            if env_file is not None:
                args.extend(("--env-file", str(env_file)))
            if request.stdin is not None:
                args.append("--interactive")
            args.extend((f"sha256:{self._image_id}", *command[1:]))
            try:
                stdout, _ = await _invoke(self._engine, "container creation", *args)
                try:
                    identifier = _identifier(stdout.decode("ascii").strip(), "creation")
                except (UnicodeDecodeError, SandboxBackendError) as error:
                    raise CommandError(
                        "Docker returned an invalid container ID", possibly_accepted=True
                    ) from error
            except BaseException as error:
                raise_unknown_allocation(_PRODUCT, f"container {name}", error)
            boundary = Boundary(identifier, name, sandbox_id, execution_id)
            register(boundary)
            await self._validate(boundary, request)
        except BaseException as error:
            failure = error
        cleanup_error: BaseException | None = None
        if env_file is not None:
            try:
                env_file.unlink()
            except OSError as error:
                cleanup_error = SandboxBackendError(
                    f"could not remove temporary environment file {env_file}: "
                    f"{type(error).__name__}"
                )
                cleanup_error.__cause__ = error
        raise_combined("container creation and environment cleanup failed", failure, cleanup_error)
        assert boundary is not None
        return boundary

    async def _inspect(self, boundary: Boundary) -> dict[str, object]:
        stdout, _ = await _invoke(
            self._engine,
            "container inspection",
            "container",
            "inspect",
            "--format",
            "{{json .}}",
            boundary.boundary_id,
        )
        data = json_object(stdout, _PRODUCT, "container inspection")
        if _identifier(data.get("Id"), "container inspection") != boundary.boundary_id:
            raise SandboxBackendError("Docker returned a different container identity")
        config = mapping(data.get("Config"), _PRODUCT, "container config")
        labels = mapping(config.get("Labels"), _PRODUCT, "container labels")
        if (
            labels.get(_OWNER_LABEL) != boundary.sandbox_id
            or labels.get(_EXECUTION_LABEL) != boundary.execution_id
        ):
            raise SandboxBackendError("refusing to operate on a container without ownership labels")
        return data

    async def _validate(self, boundary: Boundary, request: ExecutionRequest) -> None:
        data = await self._inspect(boundary)
        host = mapping(data.get("HostConfig"), _PRODUCT, "host config")
        config = mapping(data.get("Config"), _PRODUCT, "container config")
        if data.get("Name") not in (boundary.name, f"/{boundary.name}"):
            raise SandboxCapabilityError("Docker did not apply the owned container name")
        expected_resources: dict[str, int] = {}
        if self._limits.memory_bytes is not None:
            expected_resources.update(
                Memory=self._limits.memory_bytes, MemorySwap=self._limits.memory_bytes
            )
            if host.get("OomKillDisable") not in (None, False):
                raise SandboxCapabilityError("Docker disabled resource-limit OOM enforcement")
        if self._limits.cpu_quota is not None:
            expected_resources.update(CpuPeriod=100000, CpuQuota=self._limits.cpu_quota)
        if self._limits.process_limit is not None:
            expected_resources["PidsLimit"] = self._limits.process_limit
        if any(
            type(host.get(key)) is not int or host[key] != value
            for key, value in expected_resources.items()
        ):
            raise SandboxCapabilityError("Docker did not apply the requested resource limits")
        security = string_list(host.get("SecurityOpt"))
        cap_add = string_list(host.get("CapAdd"))
        if (
            host.get("NetworkMode") != "none"
            or host.get("ReadonlyRootfs") is not self._read_only_root
            or host.get("Privileged") is not False
            or host.get("PidMode") not in ("", "private")
            or host.get("UTSMode") not in ("", "private")
            or host.get("IpcMode") != "private"
            or host.get("CgroupnsMode") != "private"
            or host.get("UsernsMode") not in (None, "")
            or host.get("AutoRemove") is True
            or cap_add != []
            or not security
            or not set(security) <= _NO_NEW_PRIVILEGES
        ):
            raise SandboxCapabilityError("Docker did not apply the required container isolation")
        self._validate_mounts(data, host, config)
        log_config = mapping(host.get("LogConfig"), _PRODUCT, "logging config")
        restart = mapping(host.get("RestartPolicy"), _PRODUCT, "restart policy")
        if log_config.get("Type") != "none" or restart.get("Name") not in ("", "no"):
            raise SandboxCapabilityError("Docker changed container logging or enabled restart")
        command = _bootstrap.command(self._limits.checks(), request.argv, boundary.execution_id)
        healthcheck = config.get("Healthcheck")
        if (
            config.get("User") != f"{_USER}:{_USER}"
            or _identifier(data.get("Image"), "container image") != self._image_id
            or config.get("WorkingDir") != request.cwd
            or config.get("Entrypoint") != [command[0]]
            or (string_list(config.get("Cmd")) or []) != list(command[1:])
            or config.get("Tty") is not False
            or config.get("OpenStdin") is not (request.stdin is not None)
            or not isinstance(healthcheck, dict)
            or healthcheck.get("Test") != ["NONE"]
        ):
            raise SandboxCapabilityError(
                "Docker changed the requested image, command or execution controls"
            )
        expected = {
            entry.split("=", 1)[0]: entry for entry in self._image_environment if "=" in entry
        }
        expected.update({key: f"{key}={value}" for key, value in request.environment.items()})
        environment = string_list(config.get("Env"))
        if environment is None:
            raise SandboxCapabilityError("Docker returned an invalid container environment")
        allowed = set(expected.values())
        if self._engine.podman and "container" not in expected:
            allowed.add(_PODMAN_MARKER)
        if len(environment) != len(set(environment)) or not (
            set(expected.values()) <= set(environment) <= allowed
        ):
            raise SandboxCapabilityError("Docker added or changed container environment values")

    def _validate_mounts(
        self, data: dict[str, object], host: dict[str, object], config: dict[str, object]
    ) -> None:
        if self._volume_ready:
            self._validate_workspace_mounts(host.get("Mounts"), data.get("Mounts"))
        elif host.get("Mounts") not in (None, []) or data.get("Mounts") not in (None, []):
            raise SandboxCapabilityError("Docker added an unexpected mount, volume or device")
        if (
            string_list(host.get("Binds")) != []
            or host.get("Devices") not in (None, [])
            or host.get("VolumesFrom") not in (None, [])
            or config.get("Volumes") not in (None, {})
        ):
            raise SandboxCapabilityError("Docker added an unexpected mount, volume or device")
        tmpfs = host.get("Tmpfs")
        if self._scratch_bytes is None:
            if tmpfs not in (None, {}):
                raise SandboxCapabilityError("Docker added an unexpected tmpfs mount")
            return
        mounts = mapping(tmpfs, _PRODUCT, "tmpfs mounts")
        options = mounts.get("/tmp")
        parts = set(options.split(",")) if isinstance(options, str) else set()
        required = {"rw", f"size={self._scratch_bytes}", "nosuid", "nodev"}
        if self._scratch_inodes is not None:
            required.add(f"nr_inodes={self._scratch_inodes}")
        if set(mounts) != {"/tmp"} or not required.issubset(parts):
            raise SandboxCapabilityError("Docker did not apply the size-capped scratch tmpfs")

    @override
    async def start_boundary(self, start: BoundaryStartRequest, /) -> asyncio.subprocess.Process:
        boundary = start.boundary
        request = start.execution
        boundary.start_requested = True
        args = ["start", "--attach"]
        if request.stdin is not None:
            args.append("--interactive")
        args.append(boundary.boundary_id)
        process: asyncio.subprocess.Process | None = None
        failure: BaseException | None = None
        try:
            async with asyncio.timeout(self._engine.command_timeout):
                process = await self._engine.runner.spawn(
                    CommandRequest(self._engine.command(*args), stdin=request.stdin is not None)
                )
                if process.stdout is None:
                    raise SandboxBackendError("Docker attach client has no output pipe")
                expected = _bootstrap.marker(boundary.execution_id)
                if await process.stdout.readexactly(len(expected)) != expected:
                    raise SandboxCapabilityError(
                        "Docker workload prelude did not verify kernel isolation before exec"
                    )
        except asyncio.IncompleteReadError as error:
            failure = SandboxCapabilityError(
                "Docker workload prelude rejected the kernel-reported isolation or limits"
            )
            failure.__cause__ = error
        except OSError as error:
            failure = SandboxExecutionError(f"Docker attach startup failed: {type(error).__name__}")
            failure.__cause__ = error
        except BaseException as error:
            failure = error
        if failure is not None:
            cleanup = (
                await settle(asyncio.create_task(reap_client(process, _PRODUCT)))
                if process is not None
                else None
            )
            raise_combined(
                "Docker attach startup and cleanup failed",
                failure,
                cleanup.error if cleanup is not None else None,
                cleanup.interrupted if cleanup is not None else None,
            )
        assert process is not None
        return process

    @override
    async def workload_exited(self, boundary: Boundary) -> None:
        # The container stops with its init process, which closes the attach pipes.
        return None

    @override
    async def exit_code(self, query: ExitCodeRequest, /) -> int:
        boundary = query.boundary
        client_exit_code = query.client_exit_code
        driver = _DockerDriver(self._engine, self, boundary)
        observation = await driver.observe()
        # The engine can record the exit slightly after attach returns.
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _EXIT_SETTLE_SECONDS
        while (
            observation.state in (BoundaryState.RUNNING, BoundaryState.UNKNOWN)
            and loop.time() < deadline
        ):
            await asyncio.sleep(_EXIT_SETTLE_INTERVAL)
            observation = await driver.observe()
        if observation.state is not BoundaryState.EXITED or observation.exit_code is None:
            raise SandboxExecutionError(
                f"Docker attach ended without an exited container (observed "
                f"{observation.detail or observation.state.value})"
            )
        if client_exit_code != observation.exit_code:
            raise SandboxExecutionError(
                "Docker attach exited with a status different from the container"
            )
        return observation.exit_code

    @override
    async def terminate(self, termination: BoundaryTerminationRequest, /) -> TerminationReport:
        boundary = termination.boundary
        policy = termination.policy
        force_requested = termination.force_requested
        thaw: BaseException | None = None
        if boundary.boundary_id in self._paused:
            # Docker refuses to signal a paused container, and a frozen task cannot
            # handle SIGTERM, so termination resumes it first.
            try:
                await self._resume(boundary)
                self._paused.discard(boundary.boundary_id)
            except SandboxError as error:
                thaw = error
        try:
            report = await terminate_boundary(
                DriverTerminationRequest(
                    _DockerDriver(self._engine, self, boundary),
                    policy,
                    force_requested,
                    progress=boundary.termination_progress,
                )
            )
        except BaseException as error:
            raise_with_cleanup("Docker resume and termination failed", error, thaw)
        self._paused.discard(boundary.boundary_id)
        if thaw is None:
            return report
        return replace(
            report,
            notes=(
                *report.notes,
                f"the paused container could not be resumed first ({type(thaw).__name__})",
            ),
        )

    def _status(self, data: dict[str, object]) -> object:
        return mapping(data.get("State"), _PRODUCT, "container state").get("Status")

    @override
    async def pause_boundary(self, boundary: Boundary) -> None:
        if not _can_pause(self._engine):
            raise SandboxCapabilityError(_pause_evidence(True, self._engine).detail)
        if self._status(await self._inspect(boundary)) != "running":
            raise SandboxExecutionError("only a running Docker container can be paused")
        # Recorded first so termination resumes a container whose pause was interrupted.
        self._paused.add(boundary.boundary_id)
        try:
            await _invoke(self._engine, "container pause", "pause", boundary.boundary_id)
            if self._status(await self._inspect(boundary)) != "paused":
                raise SandboxBackendError("Docker did not pause the container")
        except BaseException as error:
            resume = await settle(asyncio.create_task(self._resume(boundary)))
            if resume.error is None:
                self._paused.discard(boundary.boundary_id)
            raise_with_cleanup(
                "Docker pause and resume failed", error, resume.error, resume.interrupted
            )

    @override
    async def resume_boundary(self, boundary: Boundary) -> None:
        await self._resume(boundary)
        if self._status(await self._inspect(boundary)) == "paused":
            raise SandboxBackendError("Docker did not resume the container")
        self._paused.discard(boundary.boundary_id)

    async def _resume(self, boundary: Boundary) -> None:
        try:
            await _invoke(self._engine, "container unpause", "unpause", boundary.boundary_id)
        except SandboxBackendError:
            # The container may already be running, or a concurrent stop ended it.
            if not await _DockerDriver(self._engine, self, boundary).exists():
                return
            if self._status(await self._inspect(boundary)) == "paused":
                raise

    def _owner(self) -> str:
        if self._sandbox_id is None:
            raise AssertionError("instance resources need a sandbox ID")
        return self._sandbox_id

    def _workspace_mount(self) -> str:
        return f"type=volume,source={self._volume},destination={_WORKSPACE},volume-nocopy"

    def _validate_workspace_mounts(self, requested: object, applied: object) -> None:
        if (
            not isinstance(requested, list)
            or len(requested) != 1
            or not isinstance(applied, list)
            or len(applied) != 1
        ):
            raise SandboxCapabilityError("Docker did not mount exactly the owned workspace")
        mount = mapping(requested[0], _PRODUCT, "requested workspace mount")
        options = mapping(mount.get("VolumeOptions"), _PRODUCT, "workspace volume options")
        driver = options.get("DriverConfig")
        driver_config = mapping(driver, _PRODUCT, "workspace driver") if driver is not None else {}
        actual = mapping(applied[0], _PRODUCT, "workspace mount")
        if (
            mount.get("Type") != "volume"
            or mount.get("Source") != self._volume
            or mount.get("Target") != _WORKSPACE
            or mount.get("ReadOnly") not in (None, False)
            or any(mount.get(key) is not None for key in ("BindOptions", "TmpfsOptions"))
            or options.get("NoCopy") is not True
            or options.get("Subpath") not in (None, "")
            or driver_config.get("Name") not in (None, "", "local")
            or driver_config.get("Options") not in (None, {})
            or actual.get("Type") != "volume"
            or actual.get("Name") != self._volume
            or actual.get("Destination") != _WORKSPACE
            or actual.get("Driver") != "local"
            or actual.get("RW") is not True
        ):
            raise SandboxCapabilityError("Docker did not mount exactly the owned workspace")

    async def _owned_volume(self) -> bool:
        """Report whether the owned workspace volume exists, proving its owner label."""
        sandbox_id = self._owner()
        name = self._volume
        if name is None:
            return False
        stdout, _ = await _invoke(
            self._engine,
            "owned volume listing",
            "volume",
            "ls",
            "--filter",
            f"name={name}",
            "--format",
            "{{.Name}}",
        )
        if name not in stdout.decode("utf-8", "replace").split():
            return False
        stdout, _ = await _invoke(
            self._engine, "volume inspection", "volume", "inspect", "--format", "{{json .}}", name
        )
        data = json_object(stdout, _PRODUCT, "volume inspection")
        labels = mapping(data.get("Labels"), _PRODUCT, "volume labels")
        if (
            data.get("Name") != name
            or data.get("Driver") != "local"
            or data.get("Scope") != "local"
            or labels.get(_OWNER_LABEL) != sandbox_id
            or (
                self._recovery is not None
                and labels.get(_ALLOCATION_LABEL)
                != self._recovery.resource_token(RecoveryResource("volume", name))
            )
        ):
            raise SandboxBackendError("refusing to operate on a volume without ownership labels")
        return True

    async def _allocate_workspace(self) -> None:
        sandbox_id = self._owner()
        volume = f"isolattice-{sandbox_id}-workspace"
        if self._recovery is not None:
            await self._recovery.record_resource(RecoveryResource("volume-intent", volume))
        self._volume = volume
        self._volume_pending = True
        labels = ["--label", f"{_OWNER_LABEL}={sandbox_id}"]
        if self._recovery is not None:
            labels.extend(
                (
                    "--label",
                    f"{_ALLOCATION_LABEL}={
                        self._recovery.resource_token(RecoveryResource('volume', volume))
                    }",
                )
            )
        try:
            await _invoke(
                self._engine,
                "volume creation",
                "volume",
                "create",
                "--driver",
                "local",
                *labels,
                volume,
            )
        except BaseException as error:
            if isinstance(error, CommandError) and not error.possibly_accepted:
                self._volume = None
                self._volume_pending = False
            raise_unknown_allocation(_PRODUCT, f"workspace volume {volume}", error)
        self._volume_pending = False
        if self._recovery is not None:
            await self._recovery.record_resource(RecoveryResource("volume", volume))
        if not await self._owned_volume():
            raise SandboxBackendError("Docker did not create the owned workspace volume")
        stdout, _ = await _invoke(
            self._engine, "volume inspection", "volume", "inspect", "--format", "{{json .}}", volume
        )
        data = json_object(stdout, _PRODUCT, "volume inspection")
        if (
            data.get("Driver") != "local"
            or data.get("Options") not in (None, {})
            or data.get("Scope") != "local"
        ):
            raise SandboxCapabilityError(
                "Docker created the workspace volume with unexpected driver options"
            )
        await self._with_helper(self._seed)
        self._volume_ready = True

    async def _seed(self, helper: str) -> None:
        # Extracting a root entry at "/" is what makes Docker chown the mount point.
        await _invoke(
            self._engine,
            "workspace ownership",
            "cp",
            "--archive",
            "-",
            f"{helper}:/",
            stdin=_seed_archive(),
        )
        stdout, _ = await _invoke(
            self._engine, "workspace ownership check", "cp", f"{helper}:{_WORKSPACE}", "-"
        )
        if _workspace_owner(stdout) != (_USER, _USER):
            raise SandboxCapabilityError(
                "Docker did not give the workload user ownership of the workspace"
            )

    async def _with_helper(self, action: Callable[[str], Awaitable[None]]) -> None:
        """Run ``action`` with a never-started owned container that mounts the workspace."""
        sandbox_id = self._owner()
        name = f"isolattice-{sandbox_id}-{_TRANSFER}"
        if self._helper_pending or self._helper_ids:
            raise SandboxBackendError("a Docker workspace transfer helper is still owned")
        if self._recovery is not None and not self._helper_intent_recorded:
            await self._recovery.record_resource(RecoveryResource("helper-intent", _TRANSFER))
            self._helper_intent_recorded = True
        failure: BaseException | None = None
        try:
            self._helper_pending = True
            try:
                stdout, _ = await _invoke(
                    self._engine,
                    "transfer helper creation",
                    "create",
                    "--name",
                    name,
                    "--label",
                    f"{_OWNER_LABEL}={sandbox_id}",
                    "--label",
                    f"{_EXECUTION_LABEL}={_TRANSFER}",
                    "--network",
                    "none",
                    "--cap-drop",
                    "ALL",
                    "--security-opt",
                    "no-new-privileges",
                    "--user",
                    f"{_USER}:{_USER}",
                    "--log-driver",
                    "none",
                    "--restart",
                    "no",
                    "--pull",
                    "never",
                    "--entrypoint",
                    "/bin/sh",
                    "--mount",
                    self._workspace_mount(),
                    f"sha256:{self._image_id}",
                )
                helper = _identifier(stdout.decode("ascii", "replace").strip(), "helper creation")
            except BaseException as error:
                if isinstance(error, CommandError) and not error.possibly_accepted:
                    self._helper_pending = False
                raise_unknown_allocation(_PRODUCT, f"transfer helper {name}", error)
            self._helper_ids.add(helper)
            self._helper_pending = False
            data = await self._inspect(Boundary(helper, name, sandbox_id, _TRANSFER))
            host = mapping(data.get("HostConfig"), _PRODUCT, "helper host config")
            if data.get("Name") not in (name, f"/{name}") or self._status(data) != "created":
                raise SandboxBackendError("the Docker transfer helper is not a new owned container")
            self._validate_workspace_mounts(host.get("Mounts"), data.get("Mounts"))
            await action(helper)
        except BaseException as error:
            failure = error
        cleanup = await settle(asyncio.create_task(self._remove_helpers()))
        raise_combined(
            "Docker workspace transfer and helper cleanup failed",
            failure,
            cleanup.error,
            cleanup.interrupted,
        )

    async def _helpers(self) -> list[str]:
        stdout, _ = await _invoke(
            self._engine,
            "transfer helper listing",
            "ps",
            "--all",
            "--no-trunc",
            "--filter",
            f"label={_OWNER_LABEL}={self._owner()}",
            "--filter",
            f"label={_EXECUTION_LABEL}={_TRANSFER}",
            "--format",
            "{{.ID}}",
        )
        return sorted(
            {
                _identifier(line, "transfer helper listing")
                for line in stdout.decode("ascii", "replace").split()
            }
        )

    async def _remove_helpers(self) -> None:
        sandbox_id = self._owner()
        name = f"isolattice-{sandbox_id}-{_TRANSFER}"
        if self._helper_pending:
            raise TerminationVerificationError(
                "Docker transfer helper allocation remains uncertain"
            )
        if not set(await self._helpers()).issubset(self._helper_ids):
            raise TerminationVerificationError("Docker found an unrecorded workspace helper")

        async def exists(identifier: str) -> bool:
            stdout, _ = await _invoke(
                self._engine,
                "transfer helper identity listing",
                "ps",
                "--all",
                "--no-trunc",
                "--format",
                "{{.ID}}",
            )
            return identifier in {
                _identifier(line, "transfer helper identity listing")
                for line in stdout.decode("ascii", "replace").split()
            }

        for helper in tuple(self._helper_ids):
            if not await exists(helper):
                self._helper_ids.remove(helper)
                continue
            data = await self._inspect(Boundary(helper, name, sandbox_id, _TRANSFER))
            if data.get("Name") not in (name, f"/{name}"):
                raise TerminationVerificationError("Docker workspace helper identity changed")
            # Without --force, removal fails rather than deleting a running container.
            await _invoke(self._engine, "transfer helper removal", "rm", helper)
            if await exists(helper):
                raise TerminationVerificationError(
                    "a Docker workspace transfer helper still exists"
                )
            self._helper_ids.remove(helper)

    async def _workspace_volume(self) -> None:
        if not self._volume_ready or self._volume is None:
            raise SandboxCapabilityError("this Docker instance has no workspace volume")
        if not await self._owned_volume():
            raise SandboxBackendError("the owned Docker workspace volume no longer exists")

    async def _discard(self, path: Path, failure: BaseException | None) -> None:
        cleanup = await settle(asyncio.create_task(asyncio.to_thread(path.unlink, missing_ok=True)))
        raise_combined(
            "Docker workspace transfer and staging cleanup failed",
            failure,
            cleanup.error,
            cleanup.interrupted,
        )

    @override
    async def export_workspace(self, request: WorkspaceExportRequest, /) -> None:
        if not isinstance(request, WorkspaceExportRequest):
            raise TypeError("request must be a WorkspaceExportRequest")
        destination = request.destination
        await self._workspace_volume()
        exported = destination.with_name(f"{destination.name}.docker")

        async def export(helper: str) -> None:
            await transfer_command(
                self._engine.runner,
                self._engine.command("cp", f"{helper}:{_WORKSPACE}", "-"),
                product=_PRODUCT,
                operation="workspace export",
                timeout=self._engine.transfer_timeout,
                max_bytes=_MAX_TRANSFER_BYTES,
                destination=exported,
            )
            await asyncio.to_thread(_strip_workspace, exported, destination)

        failure: BaseException | None = None
        try:
            await self._with_helper(export)
        except BaseException as error:
            failure = error
        await self._discard(exported, failure)

    @override
    async def import_workspace(self, request: WorkspaceImportRequest, /) -> None:
        if not isinstance(request, WorkspaceImportRequest):
            raise TypeError("request must be a WorkspaceImportRequest")
        source = request.source
        await self._workspace_volume()
        staged = source.with_name(f"{source.name}.docker")

        async def populate(helper: str) -> None:
            await transfer_command(
                self._engine.runner,
                self._engine.command("cp", "--archive", "-", f"{helper}:/"),
                product=_PRODUCT,
                operation="workspace import",
                timeout=self._engine.transfer_timeout,
                max_bytes=_MAX_TRANSFER_BYTES,
                source=staged,
            )

        failure: BaseException | None = None
        try:
            await asyncio.to_thread(_prefix_workspace, source, staged)
            await self._with_helper(populate)
        except BaseException as error:
            failure = error
        await self._discard(staged, failure)

    @override
    async def snapshot_boundary(self, snapshot: BoundarySnapshotRequest, /) -> None:
        boundary = snapshot.boundary
        destination = snapshot.destination
        evidence = _workspace_evidence(True, self._engine, snapshots=True)
        if evidence.state is not CapabilityState.SUPPORTED:
            raise SandboxCapabilityError(evidence.detail)
        if self._status(await self._inspect(boundary)) != "running":
            raise SandboxExecutionError("only a running Docker container can be snapshotted")
        # Recorded first so termination resumes a container whose snapshot was interrupted.
        self._paused.add(boundary.boundary_id)
        failure: BaseException | None = None
        try:
            await _invoke(self._engine, "container pause", "pause", boundary.boundary_id)
            if self._status(await self._inspect(boundary)) != "paused":
                raise SandboxBackendError("Docker did not pause the container for its snapshot")
            await _invoke(
                self._engine,
                "container export",
                "export",
                "--output",
                str(destination),
                boundary.boundary_id,
                timeout=self._engine.transfer_timeout,
            )
            if not await asyncio.to_thread(destination.is_file):
                raise SandboxBackendError("Docker did not write the container snapshot")
        except BaseException as error:
            failure = error
        resume = await settle(asyncio.create_task(self._resume(boundary)))
        if resume.error is None and resume.interrupted is None:
            self._paused.discard(boundary.boundary_id)
        raise_combined(
            "Docker container snapshot and resume failed",
            failure,
            resume.error,
            resume.interrupted,
        )

    @override
    async def import_root(self, request: RootImportRequest, /) -> None:
        if not isinstance(request, RootImportRequest):
            raise TypeError("request must be a RootImportRequest")
        source = request.source
        if self._sandbox_id is None or self._import_attempted or self._engine.podman:
            raise SandboxBackendError("this Docker session cannot import another root snapshot")
        if self._recovery is not None:
            await self._recovery.record_resource(RecoveryResource("image-intent", "snapshot"))
        self._import_attempted = True
        self._import_pending = True
        labels = ["--change", f"LABEL {_OWNER_LABEL}={self._sandbox_id}"]
        if self._recovery is not None:
            token = self._recovery.resource_token(RecoveryResource("image", "snapshot"))
            labels.extend(("--change", f"LABEL {_ALLOCATION_LABEL}={token}"))
        try:
            stdout, _ = await _invoke(
                self._engine,
                "root snapshot import",
                "import",
                *labels,
                str(source),
                timeout=self._engine.transfer_timeout,
            )
            lines = stdout.decode("ascii", "replace").split()
            identifier = _identifier(lines[-1] if lines else "", "root snapshot import")
        except BaseException as error:
            if isinstance(error, CommandError) and not error.possibly_accepted:
                self._import_attempted = False
                self._import_pending = False
            raise_unknown_allocation(_PRODUCT, "snapshot image", error)
        self._imported_image_id = identifier
        self._import_pending = False
        stdout, _ = await _invoke(
            self._engine,
            "imported image inspection",
            "image",
            "inspect",
            "--format",
            "{{json .}}",
            f"sha256:{identifier}",
        )
        data = json_object(stdout, _PRODUCT, "imported image inspection")
        config = mapping(data.get("Config"), _PRODUCT, "imported image config")
        labels = mapping(config.get("Labels"), _PRODUCT, "imported image labels")
        environment = string_list(config.get("Env"))
        if (
            _identifier(data.get("Id"), "imported image inspection") != identifier
            or labels.get(_OWNER_LABEL) != self._sandbox_id
            or environment is None
            or (
                self._recovery is not None
                and labels.get(_ALLOCATION_LABEL)
                != self._recovery.resource_token(RecoveryResource("image", "snapshot"))
            )
        ):
            raise SandboxBackendError("Docker did not create an owned image from the snapshot")
        self._image_id = identifier
        self._image_environment = tuple(environment)

    async def _owned_images(self) -> list[str]:
        stdout, _ = await _invoke(
            self._engine,
            "owned image listing",
            "image",
            "ls",
            "--all",
            "--no-trunc",
            "--quiet",
            "--filter",
            f"label={_OWNER_LABEL}={self._owner()}",
        )
        return sorted(
            {
                _identifier(line, "owned image listing")
                for line in stdout.decode("ascii", "replace").split()
            }
        )

    async def _remove_imported_images(self) -> None:
        identifier = self._imported_image_id
        if identifier is None:
            raise TerminationVerificationError("the original Docker snapshot image ID is missing")
        if set(await self._owned_images()) - {identifier}:
            raise TerminationVerificationError("Docker found an unrecorded owned snapshot image")

        async def exists() -> bool:
            stdout, _ = await _invoke(
                self._engine,
                "imported image listing",
                "image",
                "ls",
                "--all",
                "--no-trunc",
                "--quiet",
            )
            return identifier in {
                _identifier(line, "imported image listing")
                for line in stdout.decode("ascii", "replace").split()
            }

        if not await exists():
            return
        stdout, _ = await _invoke(
            self._engine,
            "imported image inspection",
            "image",
            "inspect",
            "--format",
            "{{json .}}",
            f"sha256:{identifier}",
        )
        data = json_object(stdout, _PRODUCT, "imported image inspection")
        labels = mapping(
            mapping(data.get("Config"), _PRODUCT, "image config").get("Labels"),
            _PRODUCT,
            "image labels",
        )
        if (
            _identifier(data.get("Id"), "imported image inspection") != identifier
            or labels.get(_OWNER_LABEL) != self._owner()
            or (
                self._recovery is not None
                and labels.get(_ALLOCATION_LABEL)
                != self._recovery.resource_token(RecoveryResource("image", "snapshot"))
            )
        ):
            raise TerminationVerificationError("Docker snapshot image identity is ambiguous")
        await _invoke(self._engine, "owned image removal", "image", "rm", f"sha256:{identifier}")
        if await exists():
            raise TerminationVerificationError("an owned Docker snapshot image still exists")

    async def _remove_volume(self) -> None:
        if not await self._owned_volume():
            return
        assert self._volume is not None
        # Without --force, removal fails rather than deleting a volume still in use.
        await _invoke(self._engine, "volume removal", "volume", "rm", self._volume)
        if await self._owned_volume():
            raise TerminationVerificationError(f"Docker volume {self._volume} still exists")

    @override
    async def close(self) -> None:
        if self._closed:
            return
        self._volume_ready = False
        if self._volume_pending or self._helper_pending or self._import_pending:
            raise TerminationVerificationError(
                "Docker instance allocation remains uncertain without original identity evidence"
            )
        if self._sandbox_id is None:
            self._closed = True
            return
        failures: list[BaseException] = []
        if self._volume is not None:
            try:
                await self._remove_helpers()
            except BaseException as error:
                failures.append(error)
            else:
                try:
                    await self._remove_volume()
                except BaseException as error:
                    failures.append(error)
        if self._import_attempted:
            try:
                await self._remove_imported_images()
            except BaseException as error:
                failures.append(error)
        raise_combined("Docker instance resource cleanup failed", *failures)
        self._closed = True


class _DockerDriver(TerminationDriver):
    signal_releases = False

    def __init__(self, engine: _Engine, session: _DockerSession, boundary: Boundary) -> None:
        self._engine = engine
        self._session = session
        self._boundary = boundary
        self.boundary_id = boundary.boundary_id
        self.start_requested = boundary.start_requested

    @override
    async def observe(self) -> Observation:
        if not await self.exists():
            return Observation(BoundaryState.ABSENT)
        data = await self._session._inspect(self._boundary)
        state = mapping(data.get("State"), _PRODUCT, "container state")
        status = state.get("Status")
        if status == "created" and state.get("Running") is False and state.get("Pid") == 0:
            return Observation(BoundaryState.CREATED)
        if status in ("running", "paused", "restarting", "removing") or state.get("Running"):
            return Observation(BoundaryState.RUNNING)
        if status == "exited" and state.get("Running") is False and state.get("Pid") == 0:
            code = state.get("ExitCode")
            if type(code) is int:
                return Observation(BoundaryState.EXITED, code)
        return Observation(
            BoundaryState.UNKNOWN,
            detail=f"Docker returned an uncertain container state ({str(status)[:40]})",
        )

    @override
    async def signal(self, request: TerminationSignalRequest, /) -> None:
        if not isinstance(request, TerminationSignalRequest):
            raise TypeError("request must be a TerminationSignalRequest")
        force = request.force
        await self._session._inspect(self._boundary)
        await _invoke(
            self._engine,
            "container signal",
            "kill",
            "--signal",
            "KILL" if force else "TERM",
            self.boundary_id,
        )

    @override
    async def remove(self) -> None:
        await self._session._inspect(self._boundary)
        # Without --force, removal fails rather than deleting a running container.
        await _invoke(self._engine, "container removal", "rm", self.boundary_id)

    @override
    async def exists(self) -> bool:
        stdout, _ = await _invoke(
            self._engine,
            "container existence check",
            "ps",
            "--all",
            "--no-trunc",
            "--filter",
            f"id={self.boundary_id}",
            "--format",
            "{{.ID}}",
        )
        lines = stdout.decode("ascii", "replace").split()
        if any(_identifier(line, "container listing") != self.boundary_id for line in lines):
            raise SandboxBackendError("Docker listed an unexpected container for an exact ID")
        return bool(lines)
