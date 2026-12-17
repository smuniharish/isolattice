"""Explicit Podman execution with inspected isolation and gated resource limits."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import shutil
import sys
import tarfile
import tempfile
from dataclasses import dataclass, replace
from decimal import Decimal
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, override

from .._async import raise_combined, raise_with_cleanup, settle
from ..backend import (
    Backend,
    BackendSession,
    Boundary,
    BoundaryCheckpointRequest,
    BoundaryCreationRequest,
    BoundaryRestoreRequest,
    BoundarySnapshotRequest,
    BoundaryStartRequest,
    BoundaryTerminationRequest,
    ExitCodeRequest,
    PreparationRequest,
    RecoverablePreparationRequest,
    RecoverableReconciliationRequest,
    RecoveryContext,
    RecoveryResource,
    RestoreEnvironmentRequest,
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
    ResourceBudget,
    ResourceUsage,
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
from ._cli import (
    CommandError,
    CommandResult,
    json_object,
    mapping,
    raise_unknown_allocation,
    reap_client,
    reconcilable_id,
    run_command,
)
from ._mounts import ResolvedMount, resolve_mounts
from ._podman_log_filter import parse_timestamp

if TYPE_CHECKING:
    from collections.abc import Mapping

_ID = re.compile(r"[0-9a-f]{64}\Z")
_PRODUCT = "Podman"
_OWNER_LABEL = "io.isolattice.sandbox"
_EXECUTION_LABEL = "io.isolattice.execution"
_ALLOCATION_LABEL = "io.isolattice.allocation"
_WORKSPACE = "/workspace"
_LOG_MAX_SIZE = "16mb"
_LOG_FILTER = Path(__file__).with_name("_podman_log_filter.py")
_MAX_SPEC_BYTES = 4 * 1024 * 1024
_EXIT_SETTLE_SECONDS = 5.0
_EXIT_SETTLE_INTERVAL = 0.05
_MAX_LOG_BYTES = 64 * 1024 * 1024
_REQUIRED_NAMESPACES = frozenset({"pid", "network", "ipc", "uts", "mount", "cgroup"})
# OCI runtimes whose restore accepts --tcp-close (runc's does not).
_TCP_CLOSE_RUNTIMES = frozenset({"crun"})
_RESTORED_MOUNTS = frozenset(
    {
        "/proc",
        "/dev",
        "/sys",
        "/dev/pts",
        "/dev/mqueue",
        "/dev/shm",
        "/sys/fs/cgroup",
        "/run/.containerenv",
        "/run/secrets",
        "/etc/hosts",
        "/etc/hostname",
        "/etc/resolv.conf",
        "/tmp",
    }
)
_ENGINE_STORAGE = ("/var/lib/containers/storage/", "/run/containers/storage/")


_DEFAULT_RUNNER = SubprocessRunner()


@dataclass(frozen=True, slots=True)
class _Engine:
    executable: str
    connection: str
    command_timeout: float
    image_id: str
    baseline_capabilities: frozenset[str]
    rootless: bool = True
    cgroup_version: str = ""
    controllers: frozenset[str] = frozenset()
    transfer_timeout: float = 300.0
    runner: CommandRunner = _DEFAULT_RUNNER
    helper_interpreter: str = sys.executable
    rootless_network: str = ""

    def command(self, *args: str) -> tuple[str, ...]:
        return (self.executable, f"--connection={self.connection}", *args)


def _cpu_quota(cores: float, context: str) -> int:
    exact = Decimal(str(cores)) * 100000
    if exact != exact.to_integral_value() or not 1000 <= exact < 2**63:
        raise SandboxCapabilityError(
            f"Podman {context} CPU budget must be exactly representable in 100 ms periods "
            "with a quota between 1000 and 2^63-1 microseconds"
        )
    return int(exact)


def _memory(value: int, context: str) -> int:
    if not 6 * 1024 * 1024 <= value < 2**63:
        raise SandboxCapabilityError(f"Podman {context} memory budget must be 6 MiB to 2^63-1")
    return value


@dataclass(frozen=True, slots=True)
class _Budget:
    """Aggregate pod cgroup budget shared by every execution of an instance."""

    memory_bytes: int | None = None
    cpu_quota: int | None = None

    @classmethod
    def from_budget(cls, budget: ResourceBudget) -> _Budget:
        if budget.process_limit is not None:
            raise SandboxCapabilityError(
                "Podman pods cannot enforce an aggregate process budget; "
                "use the per-execution process_limit instead"
            )
        return cls(
            _memory(budget.memory_bytes, "instance") if budget.memory_bytes is not None else None,
            _cpu_quota(budget.cpu_cores, "instance") if budget.cpu_cores is not None else None,
        )

    @property
    def controllers(self) -> frozenset[str]:
        return frozenset(
            name
            for name, value in (("memory", self.memory_bytes), ("cpu", self.cpu_quota))
            if value is not None
        )

    def arguments(self) -> tuple[str, ...]:
        args: list[str] = []
        if self.memory_bytes is not None:
            args.extend(
                ("--memory", str(self.memory_bytes), "--memory-swap", str(self.memory_bytes))
            )
        if self.cpu_quota is not None:
            args.extend(("--cpus", str(Decimal(self.cpu_quota) / 100000)))
        return tuple(args)

    def matches(self, data: Mapping[str, object]) -> bool:
        expected: dict[str, int] = {}
        if self.memory_bytes is not None:
            expected.update(memory_limit=self.memory_bytes, memory_swap=self.memory_bytes)
        if self.cpu_quota is not None:
            expected.update(cpu_quota=self.cpu_quota, cpu_period=100000)
        return all(
            type(data.get(key)) is int and data[key] == value for key, value in expected.items()
        )


@dataclass(frozen=True, slots=True)
class _Limits:
    memory_bytes: int | None = None
    cpu_quota: int | None = None
    process_limit: int | None = None

    @classmethod
    def from_policy(cls, policy: SandboxPolicy) -> _Limits:
        memory = policy.memory_bytes
        if memory is not None:
            _memory(memory, "execution")
        if policy.process_limit is not None and policy.process_limit >= 2**63:
            raise SandboxCapabilityError("Podman process budget must be less than 2^63")
        quota = _cpu_quota(policy.cpu_cores, "execution") if policy.cpu_cores is not None else None
        return cls(memory, quota, policy.process_limit)

    @property
    def controllers(self) -> frozenset[str]:
        return frozenset(
            name
            for name, value in (
                ("memory", self.memory_bytes),
                ("cpu", self.cpu_quota),
                ("pids", self.process_limit),
            )
            if value is not None
        )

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

    def marker(self, execution_id: str) -> bytes:
        return f"ISOLATTICE_READY_{execution_id}\n".encode()

    def command(self, request: ExecutionRequest, execution_id: str) -> tuple[str, ...]:
        if not self.controllers:
            return request.argv
        checks: list[str] = []
        if self.memory_bytes is not None:
            checks.extend(
                (
                    "IFS= read -r value < /sys/fs/cgroup/memory.max || exit 125",
                    f'[ "$value" -gt 0 ] && [ "$value" -le {self.memory_bytes} ] || exit 125',
                    "IFS= read -r value < /sys/fs/cgroup/memory.swap.max || exit 125",
                    '[ "$value" = 0 ] || exit 125',
                )
            )
        if self.cpu_quota is not None:
            checks.extend(
                (
                    "IFS= read -r value < /sys/fs/cgroup/cpu.max || exit 125",
                    f'[ "$value" = "{self.cpu_quota} 100000" ] || exit 125',
                )
            )
        if self.process_limit is not None:
            checks.extend(
                (
                    "IFS= read -r value < /sys/fs/cgroup/pids.max || exit 125",
                    f'[ "$value" = "{self.process_limit}" ] || exit 125',
                )
            )
        checks.append('printf "%s\\n" "$1"; shift; exec "$@"')
        return (
            "/bin/sh",
            "-c",
            "; ".join(checks),
            "isolattice-limits",
            self.marker(execution_id).decode().rstrip("\n"),
            *request.argv,
        )


async def _invoke(
    engine: _Engine,
    operation: str,
    *args: str,
    accepted: tuple[int, ...] = (0,),
    timeout: float | None = None,  # noqa: ASYNC109 - forwarded to the bounded runner
) -> CommandResult:
    return await run_command(
        engine.runner,
        engine.command(*args),
        product=_PRODUCT,
        operation=operation,
        timeout=engine.command_timeout if timeout is None else timeout,
        accepted=accepted,
    )


def _object(data: bytes, operation: str) -> dict[str, object]:
    return json_object(data, _PRODUCT, operation)


def _mapping(value: object, context: str) -> dict[str, object]:
    return mapping(value, _PRODUCT, context)


def _identifier(value: object, context: str) -> str:
    if not isinstance(value, str) or _ID.fullmatch(value) is None:
        raise SandboxBackendError(f"Podman {context} did not return a full immutable ID")
    return value


def _can_pause(engine: _Engine) -> bool:
    # Rootless engines can freeze a container only through the cgroup v2 freezer.
    return engine.cgroup_version == "v2" or not engine.rootless


def _pause_evidence(available: bool, engine: _Engine | None) -> CapabilityEvidence:
    if not available or engine is None:
        return CapabilityEvidence(
            CapabilityState.UNSUPPORTED, "engine identity has not been established"
        )
    if not _can_pause(engine):
        return CapabilityEvidence(
            CapabilityState.UNSUPPORTED, "rootless Podman needs cgroup v2 to freeze a container"
        )
    return CapabilityEvidence(
        CapabilityState.SUPPORTED,
        "the container cgroup is frozen and the paused state is inspected; a paused "
        "container is resumed before termination",
    )


def _report(
    available: bool, error: str | None = None, *, engine: _Engine | None = None
) -> BackendReport:
    limited = CapabilityState.LIMITED if available else CapabilityState.UNSUPPORTED
    controllers = (
        engine.controllers
        if available and engine is not None and engine.cgroup_version == "v2"
        else frozenset()
    )
    capabilities = {
        Capability.FILESYSTEM_ISOLATION: CapabilityEvidence(
            limited,
            "read-only image root unless the policy requests a writable container layer; "
            "host-backed mounts are the optional owned workspace volume and explicit "
            "policy bind mounts",
        ),
        Capability.NETWORK_ISOLATION: CapabilityEvidence(
            limited,
            "engine-created network namespace: disabled by default, or an explicitly "
            "requested user-mode or bridge network with unrestricted egress; ports are "
            "never published and inbound host bindings are verified absent",
        ),
        Capability.NETWORK_ALLOWLIST: CapabilityEvidence(
            CapabilityState.UNSUPPORTED,
            "network mode none has no egress filtering; an allowlist cannot be enforced",
        ),
        Capability.PROCESS_ISOLATION: CapabilityEvidence(
            limited, "private container PID namespace; hostile-workload qualification incomplete"
        ),
        Capability.VERIFIED_TERMINATION: CapabilityEvidence(
            limited, "engine-reported boundary state and owned container removal"
        ),
        Capability.ENVIRONMENT_ISOLATION: CapabilityEvidence(
            limited, "image environment removed; explicit environment is visible to the engine"
        ),
        Capability.RESOURCE_LIMITS: CapabilityEvidence(
            limited if controllers & {"memory", "cpu", "pids"} else CapabilityState.UNSUPPORTED,
            "per-execution cgroup v2 budgets, scratch tmpfs caps and rootful pod budgets "
            "are gated individually; uncapped workspace volumes have no quota",
        ),
        Capability.SNAPSHOTS: CapabilityEvidence(
            CapabilityState.SUPPORTED if available else CapabilityState.UNSUPPORTED,
            "cold export and import of the owned workspace volume while executions are idle, "
            "and pause-consistent root-filesystem exports restored as owned images",
        ),
        Capability.CHECKPOINTS: _checkpoint_evidence(available, engine),
        Capability.PAUSE: _pause_evidence(available, engine),
        Capability.RESOURCE_MONITORING: CapabilityEvidence(
            CapabilityState.SUPPORTED
            if available and engine is not None and engine.cgroup_version == "v2"
            else CapabilityState.UNSUPPORTED,
            "engine-reported cgroup v2 statistics of the owned container: memory, "
            "cumulative CPU time and process count; peak memory is not reported",
        ),
        Capability.BIND_MOUNTS: CapabilityEvidence(
            CapabilityState.SUPPORTED if available else CapabilityState.UNSUPPORTED,
            "nosuid nodev binds of symlink-resolved host paths, read-only and noexec "
            "unless the policy opts out, verified by inspection before start",
        ),
        Capability.INSTANCE_LIMITS: _instance_evidence(available, engine, controllers),
        Capability.DISK_LIMIT: CapabilityEvidence(
            CapabilityState.SUPPORTED if available else CapabilityState.UNSUPPORTED,
            "per-execution size-capped tmpfs at /tmp, inspected before start and charged "
            "to memory; with workspace_bytes the workspace is a size-capped tmpfs volume "
            "held mounted by an infra pod; a writable root layer and uncapped workspace "
            "volumes have no quota",
        ),
        Capability.WORKSPACE: CapabilityEvidence(
            CapabilityState.SUPPORTED if available else CapabilityState.UNSUPPORTED,
            f"owned named volume mounted at {_WORKSPACE} and removed when the instance closes",
        ),
    }
    for capability, controller, detail in (
        (Capability.MEMORY_LIMIT, "memory", "cgroup memory.max with swap disabled"),
        (Capability.CPU_LIMIT, "cpu", "cgroup cpu.max bandwidth quota over 100 ms periods"),
        (Capability.PROCESS_LIMIT, "pids", "cgroup pids.max counts descendant tasks and threads"),
    ):
        capabilities[capability] = CapabilityEvidence(
            CapabilityState.SUPPORTED if controller in controllers else CapabilityState.UNSUPPORTED,
            f"{detail}; inspected and verified before workload exec"
            if controller in controllers
            else f"requires a delegated {controller} controller on cgroup v2",
        )
    return BackendReport(
        name="podman",
        available=available,
        capabilities=capabilities,
        limitations=(
            "Containers share the host kernel; kernel or engine exploits are out of scope.",
            "Each execution uses a separate container; only the optional workspace persists.",
            "The Podman engine, image, host kernel and configured connection are trusted.",
            "Environment values and command arguments are visible to the engine owner.",
            "Checkpoint archives contain workload memory and are trusted restore inputs.",
            "Container snapshots exclude the workspace volume and /tmp scratch.",
            f"Explicit engine mode: {'rootless' if engine.rootless else 'rootful'}."
            if engine is not None
            else "Engine mode has not been established.",
        ),
        error=error,
    )


def _require_supported(
    policy: SandboxPolicy, report: BackendReport, skipped: set[Capability]
) -> None:
    for capability in policy.required_capabilities:
        if capability in skipped:
            continue
        evidence = report.capabilities[capability]
        if evidence.state is not CapabilityState.SUPPORTED:
            raise SandboxCapabilityError(
                f"required capability {capability.value} is {evidence.state.value}: "
                f"{evidence.detail}"
            )


_NON_ROOT_CLIENT = (
    "Podman's Linux client refuses checkpoint and restore unless it runs as root, "
    "even against a rootful engine"
)


def _client_refuses_checkpoints() -> bool:
    if sys.platform == "linux":
        return os.geteuid() != 0
    return False


def _checkpoint_evidence(available: bool, engine: _Engine | None) -> CapabilityEvidence:
    if not available or engine is None:
        return CapabilityEvidence(
            CapabilityState.UNSUPPORTED, "requires an established rootful Podman engine"
        )
    if engine.rootless:
        return CapabilityEvidence(
            CapabilityState.UNSUPPORTED, "CRIU checkpoints require a rootful Podman engine"
        )
    if _client_refuses_checkpoints():
        return CapabilityEvidence(CapabilityState.UNSUPPORTED, _NON_ROOT_CLIENT)
    return CapabilityEvidence(
        CapabilityState.LIMITED,
        "CRIU via podman checkpoint/restore; instances must require CHECKPOINTS, which "
        "probes CRIU live and keeps size-bounded engine logs; workspaces and pod budgets "
        "cannot be combined with checkpoints",
    )


def _instance_evidence(
    available: bool, engine: _Engine | None, controllers: frozenset[str]
) -> CapabilityEvidence:
    if not available or engine is None:
        return CapabilityEvidence(
            CapabilityState.UNSUPPORTED, "requires an established rootful Podman engine"
        )
    if engine.rootless:
        return CapabilityEvidence(
            CapabilityState.UNSUPPORTED,
            "rootless cgroupfs pods were observed not to apply pod cgroup limits",
        )
    if not {"memory", "cpu"} & controllers:
        return CapabilityEvidence(
            CapabilityState.UNSUPPORTED, "requires cgroup v2 memory or cpu controllers"
        )
    return CapabilityEvidence(
        CapabilityState.SUPPORTED,
        "rootful pod cgroup memory.max (swap disabled) and cpu.max shared by all executions; "
        "aggregate process budgets are unsupported",
    )


@dataclass(frozen=True, slots=True)
class PodmanBackendConfiguration:
    """Settings for one named Podman connection.

    ``connection`` is passed to Podman as ``--connection``, so the default
    connection and ambient ``CONTAINER_HOST`` are never consulted. ``image`` must
    already be present on the engine. A rootful engine is refused unless
    ``allow_rootful`` is true. ``runner`` replaces the subprocess runner that
    starts the Podman CLI, and ``helper_interpreter`` is the Python interpreter
    that runs the trusted workspace helper; it defaults to ``sys.executable``.
    """

    connection: str
    image: str
    executable: str | None = None
    command_timeout: float = 15.0
    allow_rootful: bool = False
    transfer_timeout: float = 300.0
    runner: CommandRunner | None = None
    helper_interpreter: str | None = None

    def __post_init__(self) -> None:
        for name, value in (("connection", self.connection), ("image", self.image)):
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
        if self.helper_interpreter is not None and (
            not isinstance(self.helper_interpreter, str) or not self.helper_interpreter
        ):
            raise ValueError("helper_interpreter must be a nonempty interpreter path")


class PodmanBackend(Backend):
    """Use one named Podman connection; rootful engines require explicit opt-in."""

    def __init__(self, configuration: PodmanBackendConfiguration, /) -> None:
        if not isinstance(configuration, PodmanBackendConfiguration):
            raise TypeError("configuration must be a PodmanBackendConfiguration")
        self._connection = configuration.connection
        self._image = configuration.image
        self._executable = configuration.executable
        self._command_timeout = configuration.command_timeout
        self._allow_rootful = configuration.allow_rootful
        self._transfer_timeout = configuration.transfer_timeout
        self._runner = configuration.runner or _DEFAULT_RUNNER
        self._helper_interpreter = configuration.helper_interpreter or sys.executable

    async def _probe(self) -> _Engine:
        executable = self._executable or shutil.which("podman")
        if executable is None:
            raise SandboxBackendError("Podman executable was not found")
        provisional = _Engine(
            executable,
            self._connection,
            self._command_timeout,
            "",
            frozenset(),
            runner=self._runner,
            helper_interpreter=self._helper_interpreter,
        )
        security_result = await _invoke(
            provisional, "security discovery", "info", "--format", "{{json .Host}}"
        )
        host = _object(security_result.stdout, "security discovery")
        security = _mapping(host.get("security"), "host security")
        rootless = security.get("rootless")
        if not isinstance(rootless, bool):
            raise SandboxBackendError("Podman did not report rootless engine identity")
        if not rootless and not self._allow_rootful:
            raise SandboxCapabilityError("the explicitly configured Podman engine is not rootless")
        if security.get("seccompEnabled") is not True:
            raise SandboxCapabilityError("the configured Podman engine does not report seccomp")
        capabilities = security.get("capabilities")
        if not isinstance(capabilities, str):
            raise SandboxBackendError("Podman did not report its baseline capabilities")
        controllers = host.get("cgroupControllers")
        version = host.get("cgroupVersion")
        if (
            not isinstance(version, str)
            or not isinstance(controllers, list)
            or not all(isinstance(item, str) for item in controllers)
        ):
            raise SandboxBackendError("Podman did not report valid cgroup controller metadata")
        rootless_network = host.get("rootlessNetworkCmd", "")
        if not isinstance(rootless_network, str):
            raise SandboxBackendError("Podman reported an invalid rootless network command")
        image_result = await _invoke(
            provisional,
            "local image discovery",
            "image",
            "inspect",
            "--format",
            "{{.Id}}",
            "--",
            self._image,
        )
        try:
            image_text = image_result.stdout.decode("ascii").strip()
        except UnicodeDecodeError as error:
            raise SandboxBackendError("Podman image discovery returned an invalid ID") from error
        image_id = _identifier(image_text.removeprefix("sha256:"), "image discovery")
        return _Engine(
            executable,
            self._connection,
            self._command_timeout,
            image_id,
            frozenset(filter(None, capabilities.split(","))),
            rootless=rootless,
            cgroup_version=version,
            controllers=frozenset(controllers),
            transfer_timeout=self._transfer_timeout,
            runner=self._runner,
            helper_interpreter=self._helper_interpreter,
            rootless_network=rootless_network,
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
        if policy.network is NetworkAccess.ALLOWLIST:
            raise SandboxCapabilityError("Podman cannot enforce an egress allowlist")
        if policy.scratch_inodes is not None:
            raise SandboxCapabilityError("Podman cannot cap the scratch tmpfs inode count")
        if not policy.read_only_root and Capability.DISK_LIMIT in policy.required_capabilities:
            raise SandboxCapabilityError(
                "DISK_LIMIT cannot be required with a writable root: the container layer "
                "has no quota"
            )
        limits = _Limits.from_policy(policy)
        budget = (
            _Budget.from_budget(policy.instance_budget)
            if policy.instance_budget is not None
            else None
        )
        if (
            policy.workspace
            and policy.workspace_bytes is None
            and Capability.DISK_LIMIT in policy.required_capabilities
        ):
            raise SandboxCapabilityError(
                "DISK_LIMIT cannot be required with an uncapped workspace: set workspace_bytes"
            )
        checkpoints = Capability.CHECKPOINTS in policy.required_capabilities
        if checkpoints and (
            budget is not None
            or not policy.read_only_root
            or policy.mounts
            or policy.network is not NetworkAccess.NONE
        ):
            raise SandboxCapabilityError(
                "Podman checkpoints cannot be combined with instance budgets, "
                "a writable root, bind mounts or enabled networking"
            )
        if checkpoints and _client_refuses_checkpoints():
            raise SandboxCapabilityError(_NON_ROOT_CLIENT)
        resource_budgets = {
            Capability.MEMORY_LIMIT: limits.memory_bytes,
            Capability.CPU_LIMIT: limits.cpu_quota,
            Capability.PROCESS_LIMIT: limits.process_limit,
        }
        for capability in policy.required_capabilities:
            if capability in resource_budgets and resource_budgets[capability] is None:
                raise SandboxCapabilityError(
                    f"required capability {capability.value} needs an explicit budget"
                )
        skipped = {*resource_budgets, Capability.CHECKPOINTS}
        _require_supported(
            policy, _report(True), skipped | {Capability.INSTANCE_LIMITS, Capability.PAUSE}
        )
        engine = await self._probe()
        _require_supported(policy, _report(True, engine=engine), skipped)
        needed = limits.controllers | (budget.controllers if budget is not None else frozenset())
        if needed and engine.cgroup_version != "v2":
            raise SandboxCapabilityError("resource limits require cgroup v2")
        missing = needed - engine.controllers
        if missing:
            raise SandboxCapabilityError(
                f"resource limits require delegated controllers: {', '.join(sorted(missing))}"
            )
        if budget is not None and engine.rootless:
            raise SandboxCapabilityError(
                "instance budgets need a rootful engine: "
                + _instance_evidence(True, engine, engine.controllers).detail
            )
        if recovery is not None:
            await recovery.record_resource(
                RecoveryResource("podman-connection", self._connection_fingerprint())
            )
        if checkpoints:
            if engine.rootless:
                raise SandboxCapabilityError("CRIU checkpoints require a rootful Podman engine")
            await _probe_checkpoint(engine, sandbox_id, recovery)
        network = "none"
        if policy.network is NetworkAccess.ENABLED:
            if not engine.rootless:
                network = "bridge"
            elif engine.rootless_network in {"pasta", "slirp4netns"}:
                network = engine.rootless_network
            else:
                raise SandboxCapabilityError(
                    "the rootless Podman engine reports no supported user-mode network"
                )
        mounts = await resolve_mounts(policy.mounts)
        session = _PodmanSession(
            engine,
            limits,
            sandbox_id=sandbox_id,
            scratch_bytes=policy.scratch_bytes,
            checkpoints=checkpoints,
            read_only_root=policy.read_only_root,
            network=network,
            mounts=mounts,
            recovery=recovery,
        )
        try:
            await session._allocate_instance(
                budget, workspace=policy.workspace, workspace_bytes=policy.workspace_bytes
            )
        except BaseException as error:
            await _cleanup_failed_preparation(
                session, error, "Podman instance allocation and cleanup failed"
            )
        return session

    def _connection_fingerprint(self) -> str:
        return hashlib.sha256(self._connection.encode()).hexdigest()

    @override
    async def reconcile_recoverable(
        self, reconciliation: RecoverableReconciliationRequest, /
    ) -> tuple[TerminationReport, ...]:
        sandbox_id = reconciliation.sandbox_id
        policy = reconciliation.policy
        recovery = reconciliation.recovery
        sandbox_id = reconcilable_id(sandbox_id)
        if recovery is None or recovery.backend != _recovery_backend(self):
            raise TerminationVerificationError("Podman recovery evidence is incomplete")
        if not recovery.ready:
            if recovery.boundaries:
                raise TerminationVerificationError("Podman recovery evidence is inconsistent")
            if all(item.kind == "podman-connection" for item in recovery.resources):
                # Every allocation is preceded by a journaled intent, so none was requested.
                return ()
        connections = [item for item in recovery.resources if item.kind == "podman-connection"]
        if (
            len(connections) != 1
            or connections[0].name != self._connection_fingerprint()
            or connections[0].identifier is not None
            or connections[0].owner_id is not None
        ):
            raise TerminationVerificationError("Podman connection identity does not match")
        engine = await self._probe()
        session = _PodmanSession(engine, sandbox_id=sandbox_id)
        pod_name = f"isolattice-{sandbox_id}"
        holder_name = f"isolattice-{sandbox_id}-workspace"
        volume_name = holder_name
        probe_name = f"isolattice-{sandbox_id}-criu-probe"
        intent_names = {
            "pod-intent": pod_name,
            "holder-pod-intent": holder_name,
            "volume-intent": volume_name,
            "checkpoint-probe-intent": probe_name,
        }
        intents: set[str] = set()
        pods: dict[str, str] = {}
        has_volume = False
        probe: str | None = None
        for item in recovery.resources:
            if item.kind == "podman-connection":
                continue
            if item.kind in intent_names:
                if (
                    item.name != intent_names[item.kind]
                    or item.identifier is not None
                    or item.owner_id is not None
                    or item.kind in intents
                ):
                    raise TerminationVerificationError("Podman allocation intent is invalid")
                intents.add(item.kind)
            elif item.kind == "checkpoint-probe":
                if (
                    probe is not None
                    or item.name != probe_name
                    or not isinstance(item.identifier, str)
                    or _ID.fullmatch(item.identifier) is None
                    or item.owner_id is not None
                ):
                    raise TerminationVerificationError(
                        "Podman checkpoint probe identity is invalid"
                    )
                probe = item.identifier
            elif item.kind in ("pod", "holder-pod"):
                name = pod_name if item.kind == "pod" else holder_name
                if (
                    item.name != name
                    or not isinstance(item.identifier, str)
                    or _ID.fullmatch(item.identifier) is None
                    or item.owner_id is not None
                    or name in pods
                ):
                    raise TerminationVerificationError("Podman pod identity is incomplete")
                pods[name] = item.identifier
            elif item.kind == "volume":
                if (
                    has_volume
                    or item.name != volume_name
                    or item.identifier is not None
                    or item.owner_id is not None
                ):
                    raise TerminationVerificationError("Podman volume identity is invalid")
                has_volume = True
            else:
                raise TerminationVerificationError("Podman instance resource identity is ambiguous")
        confirmed = {
            "pod-intent": pod_name in pods,
            "holder-pod-intent": holder_name in pods,
            "volume-intent": has_volume,
            "checkpoint-probe-intent": probe is not None,
        }
        if not all(confirmed[intent] for intent in intents):
            raise TerminationVerificationError(
                "Podman allocation remains uncertain without its original identity"
            )
        session._pod_name = pod_name if pod_name in pods else None
        session._holder_name = holder_name if holder_name in pods else None
        session._pod_ids.update(pods)
        anchored = False
        for name in (pod_name, holder_name):
            data = await session._owned("pod", name)
            known = pods.get(name)
            if data is None:
                if known is not None and await session._pod_exists(known):
                    raise TerminationVerificationError("an owned Podman pod changed name")
                continue
            observed = _identifier(data.get("Id"), "pod recovery inspection")
            if known is None or observed != known:
                raise TerminationVerificationError("Podman found an unrecorded or replaced pod")
            anchored = True
        if probe is not None and await _inspect_probe(engine, sandbox_id, probe_name, probe):
            anchored = True
        listing = await _invoke(
            engine,
            "owned pod recovery listing",
            "pod",
            "ps",
            "--no-trunc",
            "--quiet",
            "--filter",
            f"label={_OWNER_LABEL}={sandbox_id}",
        )
        found_pods = {
            _identifier(line, "owned pod recovery listing")
            for line in listing.stdout.decode("ascii", "replace").split()
        }
        if not found_pods.issubset(pods.values()):
            raise TerminationVerificationError("Podman found an unrecorded owned pod")
        if await session._owned("volume", volume_name) is not None:
            raise TerminationVerificationError(
                "Podman cannot verify the original identity of the workspace volume"
            )
        listing = await _invoke(
            engine,
            "owned volume recovery listing",
            "volume",
            "ls",
            "--quiet",
            "--filter",
            f"label={_OWNER_LABEL}={sandbox_id}",
        )
        if listing.stdout.strip():
            raise TerminationVerificationError("Podman found an unrecorded owned volume")
        if await session._owned_images():
            raise TerminationVerificationError("Podman found an unrecorded owned image")

        boundaries: dict[str, Boundary] = {}
        for item in recovery.boundaries:
            if (
                item.kind != "container"
                or item.name != f"isolattice-{sandbox_id}-{item.execution_id}"
                or not isinstance(item.identifier, str)
                or _ID.fullmatch(item.identifier) is None
                or item.identifier in boundaries
            ):
                raise TerminationVerificationError("Podman boundary identity is incomplete")
            reconcilable_id(item.execution_id)
            boundaries[item.identifier] = Boundary(
                item.identifier, item.name, sandbox_id, item.execution_id, start_requested=True
            )
        found: set[str] = set()
        for selector in (f"label={_OWNER_LABEL}={sandbox_id}", f"name=^isolattice-{sandbox_id}-"):
            listing = await _invoke(
                engine,
                "owned container recovery listing",
                "ps",
                "--all",
                "--no-trunc",
                "--quiet",
                "--filter",
                selector,
            )
            found.update(
                _identifier(line, "owned container recovery listing")
                for line in listing.stdout.decode("ascii", "replace").split()
            )
        if probe is not None:
            found.discard(probe)
        if not found.issubset(boundaries):
            raise TerminationVerificationError("Podman found an unrecorded container")
        for identifier in found:
            boundary = boundaries[identifier]
            data = await session._inspect(boundary)
            if data.get("Name") != boundary.name:
                raise TerminationVerificationError("Podman container name changed")
            anchored = True
        # A completed preparation verified the probe's removal before it finished.
        unverified_probe = probe is not None and not recovery.ready
        if (boundaries or pods or has_volume or unverified_probe) and not anchored:
            raise TerminationVerificationError(
                "Podman cannot verify that the connection still addresses the original engine"
            )
        reports: list[TerminationReport] = []
        for boundary in boundaries.values():
            report = await session.terminate(
                BoundaryTerminationRequest(boundary, policy, asyncio.Event())
            )
            reports.append(_require_terminated(report, boundary.boundary_id))
        if probe is not None:
            await _remove_probe(engine, sandbox_id, probe_name, probe)
        await session.close()
        if await session._owned("volume", volume_name) is not None:
            raise TerminationVerificationError("Podman workspace identity became ambiguous")
        return tuple(reports)


async def _probe_checkpoint(
    engine: _Engine, sandbox_id: str, recovery: RecoveryContext | None = None
) -> None:
    """Checkpoint a short-lived hardened container to prove CRIU works on this engine."""
    name = f"isolattice-{sandbox_id}-criu-probe"
    failure: BaseException | None = None
    archive: Path | None = None
    identifier: str | None = None
    if recovery is not None:
        await recovery.record_resource(RecoveryResource("checkpoint-probe-intent", name))
    try:
        try:
            created = await _invoke(
                engine,
                "checkpoint probe creation",
                "create",
                "--name",
                name,
                "--label",
                f"{_OWNER_LABEL}={sandbox_id}",
                "--label",
                f"{_EXECUTION_LABEL}=criu-probe",
                "--network",
                "none",
                "--read-only",
                "--cap-drop",
                "ALL",
                "--security-opt",
                "no-new-privileges",
                "--user",
                "65534:65534",
                "--log-driver",
                "k8s-file",
                "--log-opt",
                f"max-size={_LOG_MAX_SIZE}",
                "--pull",
                "never",
                "--entrypoint",
                "/bin/sleep",
                engine.image_id,
                "60",
            )
            identifier = _identifier(created.stdout.decode("ascii").strip(), "probe creation")
        except BaseException as error:
            raise_unknown_allocation(_PRODUCT, f"checkpoint probe {name}", error)
        if recovery is not None:
            await recovery.record_resource(RecoveryResource("checkpoint-probe", name, identifier))
        await _invoke(engine, "checkpoint probe start", "start", identifier)
        descriptor, raw = tempfile.mkstemp(prefix="isolattice-criu-probe-", suffix=".tar.gz")
        os.close(descriptor)
        archive = Path(raw)
        archive.unlink()
        await _invoke(
            engine,
            "checkpoint probe",
            "container",
            "checkpoint",
            "--leave-running",
            "--export",
            str(archive),
            identifier,
            timeout=engine.transfer_timeout,
        )
        if not archive.is_file() or archive.stat().st_size == 0:
            raise SandboxCapabilityError("the Podman CRIU probe produced no checkpoint archive")
    except BaseException as error:
        failure = error
    cleanup: list[BaseException] = []
    if identifier is not None:
        removal = await settle(
            asyncio.create_task(_remove_probe(engine, sandbox_id, name, identifier))
        )
        if removal.error is not None:
            cleanup.append(removal.error)
        if removal.interrupted is not None:
            cleanup.append(removal.interrupted)
    if archive is not None:
        try:
            archive.unlink(missing_ok=True)
        except OSError as error:
            cleanup.append(error)
    if failure is not None and isinstance(failure, CommandError):
        replacement = SandboxCapabilityError(
            "the configured Podman engine could not checkpoint a probe container with CRIU"
        )
        replacement.__cause__ = failure
        failure = replacement
    raise_combined("Podman CRIU probe and cleanup failed", failure, *cleanup)


async def _inspect_probe(engine: _Engine, sandbox_id: str, name: str, identifier: str) -> bool:
    """Report whether the recorded CRIU probe container exists, verifying its identity."""
    exists = await _invoke(
        engine,
        "checkpoint probe existence",
        "container",
        "exists",
        identifier,
        accepted=(0, 1),
    )
    if exists.returncode == 1:
        return False
    inspect = await _invoke(
        engine,
        "checkpoint probe inspection",
        "container",
        "inspect",
        identifier,
        "--format",
        "{{json .}}",
    )
    data = _object(inspect.stdout, "checkpoint probe inspection")
    labels = _mapping(_mapping(data.get("Config"), "container config").get("Labels"), "labels")
    if (
        _identifier(data.get("Id"), "checkpoint probe inspection") != identifier
        or data.get("Name") != name
        or labels.get(_OWNER_LABEL) != sandbox_id
        or labels.get(_EXECUTION_LABEL) != "criu-probe"
    ):
        raise TerminationVerificationError("Podman checkpoint probe identity is ambiguous")
    return True


async def _remove_probe(engine: _Engine, sandbox_id: str, name: str, identifier: str) -> None:
    if not await _inspect_probe(engine, sandbox_id, name, identifier):
        return
    await _invoke(
        engine,
        "checkpoint probe removal",
        "rm",
        "--force",
        "--ignore",
        "--time",
        "0",
        identifier,
    )
    exists = await _invoke(
        engine,
        "checkpoint probe existence",
        "container",
        "exists",
        identifier,
        accepted=(0, 1),
    )
    if exists.returncode != 1:
        raise TerminationVerificationError("Podman checkpoint probe still exists")


def _spec_mapping(value: object, context: str) -> dict[str, object]:
    if not isinstance(value, dict) or not all(isinstance(key, str) for key in value):
        raise SandboxArtifactError(f"checkpoint spec {context} is missing or invalid")
    return value


def _workspace_sources(volume: str) -> frozenset[str]:
    return frozenset(f"{root}volumes/{volume}/_data" for root in _ENGINE_STORAGE)


def _validate_spec(data: bytes, workspace: str | None = None) -> None:
    """Reject checkpoint specs that would restore outside the hardened container shape.

    ``workspace`` is this instance's workspace volume; when given, the spec must
    bind exactly that volume at the workspace path, and otherwise it must bind none.
    """
    try:
        spec = _spec_mapping(json.loads(data), "document")
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise SandboxArtifactError("checkpoint spec is not valid JSON") from error
    process = _spec_mapping(spec.get("process"), "process")
    user = _spec_mapping(process.get("user"), "user")
    groups = user.get("additionalGids", [])
    if (
        user.get("uid") != 65534
        or user.get("gid") != 65534
        or not isinstance(groups, list)
        or any(group != 65534 for group in groups)
    ):
        raise SandboxArtifactError("checkpoint spec does not run as the unprivileged user")
    if process.get("noNewPrivileges") is not True:
        raise SandboxArtifactError("checkpoint spec does not set no-new-privileges")
    capabilities = _spec_mapping(process.get("capabilities", {}), "capabilities")
    if any(value not in (None, []) for value in capabilities.values()):
        raise SandboxArtifactError("checkpoint spec grants Linux capabilities")
    if _spec_mapping(spec.get("root"), "root").get("readonly") is not True:
        raise SandboxArtifactError("checkpoint spec does not use a read-only root")
    linux = _spec_mapping(spec.get("linux"), "linux")
    namespaces = linux.get("namespaces")
    if not isinstance(namespaces, list):
        raise SandboxArtifactError("checkpoint spec namespaces are invalid")
    kinds: set[object] = set()
    for entry in namespaces:
        namespace = _spec_mapping(entry, "namespace")
        if namespace.get("path") not in (None, ""):
            raise SandboxArtifactError("checkpoint spec joins an existing namespace")
        kinds.add(namespace.get("type"))
    if kinds != _REQUIRED_NAMESPACES:
        raise SandboxArtifactError("checkpoint spec does not use exactly the private namespaces")
    if linux.get("devices") not in (None, []):
        raise SandboxArtifactError("checkpoint spec adds devices")
    masked = linux.get("maskedPaths")
    if not isinstance(linux.get("seccomp"), dict) or not isinstance(masked, list) or not masked:
        raise SandboxArtifactError("checkpoint spec lacks seccomp or masked paths")
    mounts = spec.get("mounts")
    if not isinstance(mounts, list):
        raise SandboxArtifactError("checkpoint spec mounts are invalid")
    held = False
    for entry in mounts:
        mount = _spec_mapping(entry, "mount")
        options = mount.get("options", [])
        source = mount.get("source")
        if workspace is not None and mount.get("destination") == _WORKSPACE:
            if (
                held
                or mount.get("type") != "bind"
                or source not in _workspace_sources(workspace)
                or not isinstance(options, list)
                or not {"nosuid", "nodev"}.issubset(options)
            ):
                raise SandboxArtifactError(
                    "checkpoint spec does not mount exactly this instance's workspace"
                )
            held = True
            continue
        if mount.get("destination") not in _RESTORED_MOUNTS or not isinstance(options, list):
            raise SandboxArtifactError("checkpoint spec has an unexpected mount destination")
        if (mount.get("type") == "bind" or "bind" in options or "rbind" in options) and (
            not isinstance(source, str)
            or not source.startswith(_ENGINE_STORAGE)
            or ".." in PurePosixPath(source).parts
        ):
            raise SandboxArtifactError("checkpoint spec binds a path outside engine storage")
    if workspace is not None and not held:
        raise SandboxArtifactError("checkpoint spec does not mount this instance's workspace")


def _version_tuple(text: str, parts: int) -> tuple[int, ...] | None:
    match = re.match(r"\D*?(\d+(?:\.\d+)*)", text)
    if match is None:
        return None
    numbers = tuple(int(item) for item in match.group(1).split("."))
    return (*numbers, *([0] * parts))[:parts]


def _environment_conflicts(recorded: Mapping[str, str], current: Mapping[str, str]) -> list[str]:
    """Explain why a checkpoint from ``recorded`` cannot restore in ``current``."""
    problems = [
        f"{key} differs"
        for key in ("host.arch", "oci.runtime", "image.id")
        if recorded.get(key) != current.get(key)
    ]
    for key, parts, label in (
        ("podman.version", 1, "Podman major version differs"),
        ("host.kernel", 2, "kernel is older than the capturing kernel"),
        ("oci.version", 3, "OCI runtime is older than the capturing runtime"),
    ):
        old = _version_tuple(recorded.get(key, ""), parts)
        new = _version_tuple(current.get(key, ""), parts)
        if old is None or new is None:
            problems.append(f"{key} is missing or unparsable")
        elif (old != new) if key == "podman.version" else (new < old):
            problems.append(label)
    return problems


_CHECKPOINTED_NAME = re.compile(r"isolattice-[0-9a-f]{32}-[0-9a-f]{32}\Z")


@dataclass(frozen=True, slots=True)
class _Checkpoint:
    mark: int | None
    """Last pre-checkpoint container log timestamp, if any output was logged."""
    name: str | None
    """Name of the checkpointed container, which a restore without ``--name`` reuses."""


def _checkpoint_config(data: bytes, workspace: str | None) -> str | None:
    """Validate ``config.dump`` volumes and return the checkpointed container name."""
    try:
        config = _spec_mapping(json.loads(data), "configuration")
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise SandboxArtifactError("checkpoint configuration is not valid JSON") from error
    name = config.get("name")
    volumes = config.get("namedVolumes")
    entries = [] if volumes is None else volumes
    if not isinstance(entries, list):
        raise SandboxArtifactError("checkpoint configuration volumes are invalid")
    found = []
    for entry in entries:
        volume = _spec_mapping(entry, "volume")
        found.append((volume.get("volumeName"), volume.get("dest")))
    if found != ([] if workspace is None else [(workspace, _WORKSPACE)]):
        raise SandboxArtifactError(
            "checkpoint workspace volumes do not match this instance; workspace "
            "checkpoints restore only into the instance that took them"
        )
    return name if isinstance(name, str) else None


def _inspect_checkpoint(source: Path, workspace: str | None = None) -> _Checkpoint:
    """Validate a Podman checkpoint export against this instance's workspace volume."""
    found: dict[str, bytes] = {}
    limits = {
        "spec.dump": _MAX_SPEC_BYTES,
        "config.dump": _MAX_SPEC_BYTES,
        "ctr.log": _MAX_LOG_BYTES,
    }
    try:
        with tarfile.open(source, mode="r:*") as bundle:
            for member in bundle:
                key = str(PurePosixPath(member.name))
                if key not in limits:
                    continue
                if key in found:
                    raise SandboxArtifactError(f"checkpoint archive repeats {key}")
                if not member.isreg() or member.size > limits[key]:
                    raise SandboxArtifactError(f"checkpoint archive {key} is invalid or too large")
                stream = bundle.extractfile(member)
                if stream is None:
                    raise SandboxArtifactError(f"checkpoint archive {key} is unreadable")
                with stream:
                    found[key] = stream.read(limits[key] + 1)
    except (tarfile.TarError, OSError, EOFError) as error:
        raise SandboxArtifactError("checkpoint archive is not a readable Podman export") from error
    if "spec.dump" not in found or "ctr.log" not in found or "config.dump" not in found:
        raise SandboxArtifactError(
            "checkpoint archive lacks its spec, configuration or container log; only "
            "checkpoints from CHECKPOINTS-enabled Podman instances can be restored"
        )
    _validate_spec(found["spec.dump"], workspace)
    name = _checkpoint_config(found["config.dump"], workspace)
    entries = [line for line in found["ctr.log"].splitlines() if line.strip()]
    if not entries:
        return _Checkpoint(None, name)
    try:
        return _Checkpoint(parse_timestamp(entries[-1].split(b" ", 1)[0]), name)
    except ValueError as error:
        raise SandboxArtifactError("checkpoint container log has an invalid timestamp") from error


def _workspace_tmpfs(size: int) -> str:
    return f"size={size},nodev,nosuid"


def _volume_options_match(options: object, size: int | None) -> bool:
    """Check that an inspected workspace volume has exactly the requested options."""
    if size is None:
        return options in (None, {})
    if not isinstance(options, dict):
        return False
    expected = {"type": "tmpfs", "device": "tmpfs", "o": _workspace_tmpfs(size)}
    # Podman echoes the parsed size as an extra informational SIZE key.
    return set(options) - {"SIZE"} == set(expected) and all(
        options.get(key) == value for key, value in expected.items()
    )


def _environment_file(environment: Mapping[str, str]) -> Path | None:
    if not environment:
        return None
    path: Path | None = None
    try:
        descriptor, name = tempfile.mkstemp(prefix="isolattice-env-", suffix=".env")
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
                        SandboxBackendError("could not write Podman environment file"),
                        SandboxBackendError(f"could not remove environment file: {cleanup}"),
                    ],
                ) from error
        raise SandboxBackendError("could not write Podman environment file") from error
    return path


class _PodmanSession(BackendSession):
    backend_name = "podman"

    def __init__(
        self,
        engine: _Engine,
        limits: _Limits | None = None,
        *,
        sandbox_id: str | None = None,
        scratch_bytes: int | None = None,
        checkpoints: bool = False,
        read_only_root: bool = True,
        network: str = "none",
        mounts: tuple[ResolvedMount, ...] = (),
        recovery: RecoveryContext | None = None,
    ) -> None:
        self._engine = engine
        self._network = network
        self._mounts = mounts
        self._limits = limits if limits is not None else _Limits()
        self._sandbox_id = sandbox_id
        self._scratch_bytes = scratch_bytes
        self._checkpoints = checkpoints
        self._read_only_root = read_only_root
        self._recovery = recovery
        self._image_id = engine.image_id
        self._environment: dict[str, str] | None = None
        self._import_attempted = False
        self._import_pending = False
        self._imported_image_id: str | None = None
        self._pod_name: str | None = None
        self._pod: tuple[str, str] | None = None
        self._holder_name: str | None = None
        self._pod_ids: dict[str, str] = {}
        self._pending_pods: set[str] = set()
        self._volume: str | None = None
        self._volume_pending = False
        self._volume_ready = False
        self._marks: dict[str, int | None] = {}
        self._paused: set[str] = set()
        self._closed = False

    @override
    def recovery_boundary_kind(self) -> str:
        return "container"

    @property
    @override
    def workspace_path(self) -> str | None:
        return _WORKSPACE if self._volume_ready else None

    async def _owned(self, kind: str, name: str) -> dict[str, object] | None:
        """Inspect an owned pod or volume by name; ``None`` means it does not exist."""
        exists = await _invoke(
            self._engine, f"{kind} existence check", kind, "exists", name, accepted=(0, 1)
        )
        if exists.returncode == 1:
            return None
        result = await _invoke(
            self._engine, f"{kind} inspection", kind, "inspect", name, "--format", "{{json .}}"
        )
        data = _object(result.stdout, f"{kind} inspection")
        labels = _mapping(data.get("Labels"), f"{kind} labels")
        if (
            self._sandbox_id is None
            or data.get("Name") != name
            or labels.get(_OWNER_LABEL) != self._sandbox_id
            or (kind == "volume" and data.get("Driver") != "local")
            or (
                kind == "volume"
                and self._recovery is not None
                and labels.get(_ALLOCATION_LABEL)
                != self._recovery.resource_token(RecoveryResource("volume", name))
            )
        ):
            raise SandboxBackendError(f"refusing to operate on a {kind} without ownership labels")
        return data

    async def _allocate_instance(
        self, budget: _Budget | None, *, workspace: bool, workspace_bytes: int | None = None
    ) -> None:
        if self._sandbox_id is None:
            raise AssertionError("instance resources need a sandbox ID")
        owner = f"{_OWNER_LABEL}={self._sandbox_id}"
        if budget is not None:
            pod = f"isolattice-{self._sandbox_id}"
            if self._recovery is not None:
                await self._recovery.record_resource(RecoveryResource("pod-intent", pod))
            self._pod_name = pod
            self._pending_pods.add(pod)
            try:
                created = await _invoke(
                    self._engine,
                    "pod creation",
                    "pod",
                    "create",
                    "--name",
                    pod,
                    "--label",
                    owner,
                    "--infra=false",
                    "--share=",
                    *budget.arguments(),
                )
                pod_id = _identifier(
                    created.stdout.decode("ascii", "replace").strip(), "pod creation"
                )
            except BaseException as error:
                if isinstance(error, CommandError) and not error.possibly_accepted:
                    self._pod_name = None
                    self._pending_pods.discard(pod)
                raise_unknown_allocation(_PRODUCT, f"pod {pod}", error)
            self._pod_ids[pod] = pod_id
            self._pending_pods.remove(pod)
            if self._recovery is not None:
                await self._recovery.record_resource(RecoveryResource("pod", pod, pod_id))
            data = await self._owned("pod", pod)
            if data is None:
                raise SandboxBackendError("Podman did not create the instance pod")
            cgroup = data.get("CgroupPath")
            if (
                data.get("CreateInfra") is not False
                or not isinstance(cgroup, str)
                or not cgroup
                or not budget.matches(data)
            ):
                raise SandboxCapabilityError("Podman did not apply the instance budget to the pod")
            if _identifier(data.get("Id"), "pod inspection") != pod_id:
                raise SandboxBackendError("Podman returned a different instance pod identity")
            self._pod = (pod_id, cgroup)
        if workspace:
            volume = f"isolattice-{self._sandbox_id}-workspace"
            if self._recovery is not None:
                await self._recovery.record_resource(RecoveryResource("volume-intent", volume))
            self._volume = volume
            self._volume_pending = True
            options: tuple[str, ...] = ()
            if workspace_bytes is not None:
                options = (
                    "--opt",
                    "type=tmpfs",
                    "--opt",
                    "device=tmpfs",
                    "--opt",
                    f"o={_workspace_tmpfs(workspace_bytes)}",
                )
            labels = ["--label", owner]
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
                    *labels,
                    *options,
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
            data = await self._owned("volume", volume)
            if data is None:
                raise SandboxBackendError("Podman did not create the workspace volume")
            if data.get("Driver") != "local" or not _volume_options_match(
                data.get("Options"), workspace_bytes
            ):
                raise SandboxCapabilityError(
                    "Podman created the workspace volume with unexpected driver options"
                )
            if workspace_bytes is not None:
                await self._hold_workspace(owner, volume)
            self._volume_ready = True

    async def _hold_workspace(self, owner: str, volume: str) -> None:
        """Keep the capped tmpfs volume mounted by an infra-only pod.

        A tmpfs volume loses its data once no container mounts it, so a pod whose
        infra container mounts it holds the workspace between executions. Executions
        still mount the volume by name and never join this pod.
        """
        holder = f"isolattice-{self._sandbox_id}-workspace"
        if self._recovery is not None:
            await self._recovery.record_resource(RecoveryResource("holder-pod-intent", holder))
        self._holder_name = holder
        self._pending_pods.add(holder)
        try:
            created = await _invoke(
                self._engine,
                "workspace holder creation",
                "pod",
                "create",
                "--name",
                holder,
                "--label",
                owner,
                "--network",
                "none",
                "--volume",
                f"{volume}:{_WORKSPACE}",
            )
            holder_id = _identifier(
                created.stdout.decode("ascii", "replace").strip(), "workspace holder creation"
            )
        except BaseException as error:
            if isinstance(error, CommandError) and not error.possibly_accepted:
                self._holder_name = None
                self._pending_pods.discard(holder)
            raise_unknown_allocation(_PRODUCT, f"workspace holder {holder}", error)
        self._pod_ids[holder] = holder_id
        self._pending_pods.remove(holder)
        if self._recovery is not None:
            await self._recovery.record_resource(RecoveryResource("holder-pod", holder, holder_id))
        await _invoke(self._engine, "workspace holder start", "pod", "start", holder_id)
        pod = await self._owned("pod", holder)
        held = await self._owned("volume", volume)
        if (
            pod is not None
            and _identifier(pod.get("Id"), "workspace holder inspection") != holder_id
        ):
            raise SandboxBackendError("Podman returned a different workspace holder identity")
        count = held.get("MountCount") if held is not None else None
        if (
            pod is None
            or pod.get("CreateInfra") is not True
            or pod.get("State") != "Running"
            or not isinstance(count, int)
            or count < 1
        ):
            raise SandboxBackendError("the Podman workspace holder pod does not hold the volume")

    @override
    async def close(self) -> None:
        if self._closed:
            return
        self._volume_ready = False
        if self._pending_pods or self._volume_pending or self._import_pending:
            raise TerminationVerificationError(
                "Podman instance allocation remains uncertain without original identity evidence"
            )
        failures: list[BaseException] = []
        for kind, name in (
            ("pod", self._pod_name),
            ("pod", self._holder_name),
            ("volume", self._volume),
        ):
            if name is None:
                continue
            if kind == "volume" and failures:
                continue
            try:
                data = await self._owned(kind, name)
                known = self._pod_ids.get(name) if kind == "pod" else None
                if data is None:
                    if known is not None and await self._pod_exists(known):
                        raise TerminationVerificationError("an owned Podman pod changed name")
                    continue
                target = name
                if kind == "pod":
                    target = _identifier(data.get("Id"), "pod inspection")
                    if known is None:
                        raise TerminationVerificationError("the original Podman pod ID is missing")
                    if target != known:
                        raise TerminationVerificationError("the Podman pod identity changed")
                    self._pod_ids[name] = target
                if kind == "pod" and data.get("CreateInfra") is True:
                    # Only the workspace holder has an infra container; it must stop first.
                    await _invoke(self._engine, "workspace holder stop", "pod", "stop", target)
                # Without --force, removal fails rather than deleting live executions.
                await _invoke(self._engine, f"{kind} removal", kind, "rm", target)
                exists = (
                    await self._pod_exists(target)
                    if kind == "pod"
                    else await self._owned(kind, name) is not None
                )
                if exists:
                    raise TerminationVerificationError(f"Podman {kind} {name} still exists")
            except BaseException as error:
                failures.append(error)
        if self._import_attempted:
            try:
                await self._remove_imported_images()
            except BaseException as error:
                failures.append(error)
        raise_combined("Podman instance resource cleanup failed", *failures)
        self._closed = True

    async def _pod_exists(self, identifier: str) -> bool:
        result = await _invoke(
            self._engine, "pod existence check", "pod", "exists", identifier, accepted=(0, 1)
        )
        return result.returncode == 0

    def _instance_arguments(self) -> tuple[str, ...]:
        args: list[str] = (
            ["--log-driver", "k8s-file", "--log-opt", f"max-size={_LOG_MAX_SIZE}"]
            if self._checkpoints
            else ["--log-driver", "none"]
        )
        if self._pod is not None:
            args.extend(("--pod", self._pod[0]))
        if self._scratch_bytes is not None:
            args.extend(
                (
                    "--tmpfs",
                    f"/tmp:rw,size={self._scratch_bytes},mode=1777,nosuid,nodev,notmpcopyup",
                )
            )
        if self._volume_ready:
            args.extend(
                ("--mount", f"type=volume,source={self._volume},destination={_WORKSPACE},U=true")
            )
        for mount in self._mounts:
            options = ",".join(
                f"{flag}=true"
                for flag in ("nosuid", "nodev") + (() if mount.mount.executable else ("noexec",))
            )
            args.extend(
                (
                    "--mount",
                    f"type=bind,src={mount.host_path},dst={mount.mount.target},"
                    f"ro={'true' if mount.mount.read_only else 'false'},{options}",
                )
            )
        return tuple(args)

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
            command = self._limits.command(request, execution_id)
            args = [
                "create",
                "--name",
                name,
                "--label",
                f"{_OWNER_LABEL}={sandbox_id}",
                "--label",
                f"{_EXECUTION_LABEL}={execution_id}",
                "--network",
                self._network,
                "--read-only" if self._read_only_root else "--read-only=false",
                "--read-only-tmpfs=false",
                "--cap-drop",
                "ALL",
                "--security-opt",
                "no-new-privileges",
                "--user",
                "65534:65534",
                "--pid",
                "private",
                "--ipc",
                "private",
                "--uts",
                "private",
                "--cgroupns",
                "private",
                "--http-proxy=false",
                "--unsetenv-all",
                "--no-healthcheck",
                "--image-volume",
                "ignore",
                "--no-hosts",
                "--no-hostname",
                "--pull",
                "never",
                "--workdir",
                request.cwd,
                "--entrypoint",
                command[0],
            ]
            args.extend(self._limits.arguments())
            args.extend(self._instance_arguments())
            if env_file is not None:
                args.extend(("--env-file", str(env_file)))
            if request.stdin is not None:
                args.append("--interactive")
            args.extend((self._image_id, *command[1:]))
            try:
                result = await _invoke(self._engine, "container creation", *args)
                try:
                    identifier = _identifier(result.stdout.decode("ascii").strip(), "creation")
                except (UnicodeDecodeError, SandboxBackendError) as error:
                    raise CommandError(
                        "Podman returned an invalid container ID", possibly_accepted=True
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

    @staticmethod
    def _check_owner(data: dict[str, object], boundary: Boundary) -> None:
        if _identifier(data.get("Id"), "container inspection") != boundary.boundary_id:
            raise SandboxBackendError("Podman returned a different container identity")
        config = _mapping(data.get("Config"), "container config")
        labels = _mapping(config.get("Labels"), "container labels")
        if boundary.restore_source is not None:
            # Restored containers keep the labels of the checkpointed execution; ownership
            # rests on the immutable ID returned by restore and the owned unique name.
            if data.get("Name") != boundary.name or not isinstance(labels.get(_OWNER_LABEL), str):
                raise SandboxBackendError("refusing to operate on an unowned restored container")
            return
        if (
            labels.get(_OWNER_LABEL) != boundary.sandbox_id
            or labels.get(_EXECUTION_LABEL) != boundary.execution_id
        ):
            raise SandboxBackendError("refusing to operate on a container without ownership labels")

    async def _inspect(self, boundary: Boundary) -> dict[str, object]:
        result = await _invoke(
            self._engine,
            "container inspection",
            "container",
            "inspect",
            boundary.boundary_id,
            "--format",
            "{{json .}}",
        )
        data = _object(result.stdout, "container inspection")
        self._check_owner(data, boundary)
        return data

    async def _validate(self, boundary: Boundary, request: ExecutionRequest | None) -> None:
        """Verify isolation and instance resources; ``request`` is ``None`` for restores."""
        data = await self._inspect(boundary)
        host = _mapping(data.get("HostConfig"), "host config")
        config = _mapping(data.get("Config"), "container config")
        expected_resources: dict[str, int] = {}
        if self._limits.memory_bytes is not None:
            expected_resources.update(
                Memory=self._limits.memory_bytes, MemorySwap=self._limits.memory_bytes
            )
            if host.get("OomKillDisable") is not False:
                raise SandboxCapabilityError("Podman disabled resource-limit OOM enforcement")
        if self._limits.cpu_quota is not None:
            expected_resources.update(CpuPeriod=100000, CpuQuota=self._limits.cpu_quota)
        if self._limits.process_limit is not None:
            expected_resources["PidsLimit"] = self._limits.process_limit
        if any(
            type(host.get(key)) is not int or host[key] != value
            for key, value in expected_resources.items()
        ):
            raise SandboxCapabilityError("Podman did not apply the requested resource limits")
        expected = {
            "NetworkMode": self._network,
            "PidMode": "private",
            "IpcMode": "private",
            "UTSMode": "private",
            "CgroupMode": "private",
        }
        if (
            any(host.get(key) != value for key, value in expected.items())
            or host.get("ReadonlyRootfs") is not self._read_only_root
            or host.get("Privileged") is not False
            or host.get("PortBindings") not in (None, {})
            or host.get("PublishAllPorts") not in (None, False)
        ):
            raise SandboxCapabilityError("Podman did not apply the required container isolation")
        dropped = host.get("CapDrop")
        if (
            host.get("CapAdd") not in (None, [])
            or not isinstance(dropped, list)
            or not all(isinstance(capability, str) for capability in dropped)
        ):
            raise SandboxCapabilityError("Podman capability configuration is invalid")
        if not self._engine.baseline_capabilities.issubset(set(dropped)):
            raise SandboxCapabilityError("Podman did not drop its baseline capabilities")
        security = host.get("SecurityOpt")
        if not isinstance(security, list) or "no-new-privileges" not in security:
            raise SandboxCapabilityError("Podman did not enable no-new-privileges")
        self._validate_mounts(data, host, config)
        log_config = _mapping(host.get("LogConfig"), "logging config")
        restart = _mapping(host.get("RestartPolicy"), "restart policy")
        expected_log = "k8s-file" if self._checkpoints else "none"
        if log_config.get("Type") != expected_log or restart.get("Name") != "no":
            raise SandboxCapabilityError("Podman changed container logging or enabled restart")
        if self._pod is None:
            if data.get("Pod") not in (None, ""):
                raise SandboxCapabilityError("Podman placed the container in an unexpected pod")
        elif data.get("Pod") != self._pod[0] or host.get("CgroupParent") != self._pod[1]:
            raise SandboxCapabilityError("Podman did not place the container in the budget pod")
        if config.get("User") != "65534:65534":
            raise SandboxCapabilityError("Podman did not apply the unprivileged user")
        if data.get("Image") != self._image_id:
            raise SandboxCapabilityError("Podman did not use the requested immutable image")
        if request is None:
            return
        if config.get("WorkingDir") != request.cwd:
            raise SandboxCapabilityError("Podman did not apply the requested working directory")
        command = config.get("Cmd")
        planned_command = self._limits.command(request, boundary.execution_id)
        expected_command = list(planned_command[1:])
        if command is None:
            command = []
        healthcheck = _mapping(config.get("Healthcheck"), "container healthcheck")
        if (
            config.get("Entrypoint") != [planned_command[0]]
            or command != expected_command
            or config.get("Tty") is not False
            or config.get("OpenStdin") is not (request.stdin is not None)
            or healthcheck.get("Test") != ["NONE"]
        ):
            raise SandboxCapabilityError(
                "Podman changed the requested command or execution controls"
            )
        environment_value = config.get("Env")
        expected_environment = {f"{key}={value}" for key, value in request.environment.items()}
        environment: list[object]
        if environment_value is None:
            environment = []
        elif isinstance(environment_value, list):
            environment = environment_value
        else:
            raise SandboxCapabilityError("Podman returned an invalid container environment")
        if (
            not all(isinstance(entry, str) for entry in environment)
            or len(environment) != len(expected_environment)
            or set(environment) != expected_environment
        ):
            raise SandboxCapabilityError("Podman retained or changed the container environment")

    def _validate_mounts(
        self, data: dict[str, object], host: dict[str, object], config: dict[str, object]
    ) -> None:
        if host.get("Devices") not in (None, []) or config.get("Volumes") not in (None, {}):
            raise SandboxCapabilityError("Podman added an unexpected device or image volume")
        tmpfs = host.get("Tmpfs")
        if self._scratch_bytes is None:
            if tmpfs not in (None, {}):
                raise SandboxCapabilityError("Podman added an unexpected tmpfs mount")
        else:
            mounts = _mapping(tmpfs, "tmpfs mounts")
            options = mounts.get("/tmp")
            parts = set(options.split(",")) if isinstance(options, str) else set()
            if set(mounts) != {"/tmp"} or not {
                "rw",
                f"size={self._scratch_bytes}",
                "nosuid",
                "nodev",
            }.issubset(parts):
                raise SandboxCapabilityError("Podman did not apply the size-capped scratch tmpfs")
        binds = host.get("Binds")
        mounts_value = data.get("Mounts")
        binds_list = [] if binds is None else binds
        mounts_list = [] if mounts_value is None else mounts_value
        expected = len(self._mounts) + (1 if self._volume_ready else 0)
        if (
            not isinstance(binds_list, list)
            or not isinstance(mounts_list, list)
            or len(binds_list) != expected
            or len(mounts_list) != expected
            or not all(isinstance(item, str) for item in binds_list)
        ):
            raise SandboxCapabilityError("Podman did not mount exactly the requested paths")
        bind_options: dict[str, set[str]] = {}
        for entry in binds_list:
            source, separator, rest = str(entry).partition(":/")
            target, _, options = ("/" + rest).partition(":")
            if not separator or target in bind_options:
                raise SandboxCapabilityError("Podman reported an unexpected bind entry")
            bind_options[target] = set(options.split(","))
            bind_options[target].add("source=" + source)
        by_target: dict[str, dict[str, object]] = {}
        for item in mounts_list:
            mount = _mapping(item, "container mount")
            destination = mount.get("Destination")
            if not isinstance(destination, str) or destination in by_target:
                raise SandboxCapabilityError("Podman reported an unexpected mount entry")
            by_target[destination] = mount
        if self._volume_ready:
            options = bind_options.get(_WORKSPACE, set())
            mount = by_target.get(_WORKSPACE, {})
            if (
                f"source={self._volume}" not in options
                or not {"nosuid", "nodev"}.issubset(options)
                or mount.get("Type") != "volume"
                or mount.get("Name") != self._volume
                or mount.get("RW") is not True
            ):
                raise SandboxCapabilityError("Podman did not mount exactly the owned workspace")
        for resolved in self._mounts:
            target = resolved.mount.target
            options = bind_options.get(target)
            mount = by_target.get(target)
            if options is None or mount is None:
                raise SandboxCapabilityError(f"Podman did not apply the bind mount at {target}")
            mount_options = mount.get("Options")
            flags = set(mount_options) if isinstance(mount_options, list) else set()
            required = {"nosuid", "nodev"}
            noexec = not resolved.mount.executable
            if (
                f"source={resolved.engine_path}" not in options
                or mount.get("Type") != "bind"
                or mount.get("Source") != resolved.engine_path
                or mount.get("RW") is not (not resolved.mount.read_only)
                or ("ro" in options) is not resolved.mount.read_only
                or not required.issubset(options)
                or not required.issubset(flags)
                or ("noexec" in options) is not noexec
                or ("noexec" in flags) is not noexec
            ):
                raise SandboxCapabilityError(
                    f"Podman did not apply the requested bind mount options at {target}"
                )

    @override
    async def start_boundary(self, start: BoundaryStartRequest, /) -> asyncio.subprocess.Process:
        boundary = start.boundary
        request = start.execution
        if boundary.restore_source is not None:
            return await self._follow_restored(boundary)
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
                if self._limits.controllers:
                    if process.stdout is None:
                        raise SandboxBackendError("Podman attach client has no output pipe")
                    marker = self._limits.marker(boundary.execution_id)
                    if await process.stdout.readexactly(len(marker)) != marker:
                        raise SandboxCapabilityError(
                            "Podman did not verify kernel resource limits before workload startup"
                        )
        except asyncio.IncompleteReadError as error:
            failure = SandboxCapabilityError(
                "Podman resource bootstrap ended before verifying kernel limits"
            )
            failure.__cause__ = error
        except OSError as error:
            failure = SandboxExecutionError(f"Podman attach startup failed: {type(error).__name__}")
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
                "Podman attach startup and cleanup failed",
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
        driver = _PodmanDriver(self._engine, self, boundary)
        observation = await driver.observe()
        # The engine can record the exit slightly after attach returns, passing through
        # transient states such as "stopped" or a cleared Running flag with a live Pid.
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
                f"Podman attach ended without an exited container (observed "
                f"{observation.detail or observation.state.value})"
                "; if the workload never started, check that argv[0] is an absolute path: "
                "the container environment holds only ExecutionRequest.environment"
            )
        if boundary.restore_source is not None:
            if client_exit_code != 0:
                raise SandboxExecutionError(
                    "Podman log streaming for the restored execution failed"
                )
            return observation.exit_code
        if client_exit_code != observation.exit_code:
            raise SandboxExecutionError(
                "Podman attach exited with a status different from the container"
            )
        return observation.exit_code

    async def _follow_restored(self, boundary: Boundary) -> asyncio.subprocess.Process:
        if boundary.boundary_id not in self._marks:
            raise SandboxExecutionError("the restored execution has no validated output mark")
        if not self._engine.helper_interpreter:
            raise SandboxExecutionError("restored output streaming needs a Python interpreter")
        mark = self._marks[boundary.boundary_id]
        try:
            return await self._engine.runner.spawn(
                CommandRequest(
                    (
                        self._engine.helper_interpreter,
                        "-I",
                        str(_LOG_FILTER),
                        "" if mark is None else str(mark),
                        *self._engine.command(
                            "logs", "--follow", "--timestamps", boundary.boundary_id
                        ),
                    ),
                    stdin=False,
                )
            )
        except OSError as error:
            raise SandboxExecutionError(
                f"could not stream restored Podman output: {type(error).__name__}"
            ) from error

    def _require_checkpoints(self) -> None:
        if not self._checkpoints:
            raise SandboxCapabilityError(
                "Podman checkpoints require an instance whose policy requires CHECKPOINTS"
            )

    @override
    async def checkpoint(self, checkpoint: BoundaryCheckpointRequest, /) -> None:
        boundary = checkpoint.boundary
        destination = checkpoint.destination
        leave_running = checkpoint.leave_running
        self._require_checkpoints()
        observation = await _PodmanDriver(self._engine, self, boundary).observe()
        if observation.state is not BoundaryState.RUNNING:
            raise SandboxExecutionError("only a running Podman container can be checkpointed")
        tcp = await self._closes_tcp_on_restore()
        # Uncompressed so the runtime can scan the archive for configured secrets.
        # CRIU refuses to dump an established TCP connection without --tcp-established;
        # it is passed only where restore can close or reopen such connections (crun),
        # because runc's restore can do neither. Elsewhere the dump fails.
        # The workspace volume stays with this instance and is not copied into the
        # archive, so a workspace checkpoint restores only into this instance.
        await _invoke(
            self._engine,
            "container checkpoint",
            "container",
            "checkpoint",
            *(("--leave-running",) if leave_running else ()),
            *(("--tcp-established",) if tcp else ()),
            *(("--ignore-volumes",) if self._volume_ready else ()),
            "--compress",
            "none",
            "--export",
            str(destination),
            boundary.boundary_id,
            timeout=self._engine.transfer_timeout,
        )
        if not await asyncio.to_thread(destination.is_file):
            raise SandboxBackendError("Podman did not write the checkpoint archive")

    async def _closes_tcp_on_restore(self) -> bool:
        """Whether the engine's OCI runtime accepts Podman's ``--tcp-close`` restore option."""
        runtime = (await self.artifact_environment())["oci.runtime"]
        # Podman reports a runtime configured by path as that path.
        return runtime.rsplit("/", 1)[-1] in _TCP_CLOSE_RUNTIMES

    @override
    async def restore_boundary(self, restore: BoundaryRestoreRequest, /) -> Boundary:
        source = restore.source
        sandbox_id = restore.sandbox_id
        execution_id = restore.execution_id
        register = restore.register
        keep_connections = restore.keep_connections
        self._require_checkpoints()
        workspace = self._volume if self._volume_ready else None
        if workspace is not None:
            await self._workspace_volume()
        checkpoint = await asyncio.to_thread(_inspect_checkpoint, source, workspace)
        tcp = await self._closes_tcp_on_restore()
        name = f"isolattice-{sandbox_id}-{execution_id}"
        restored_as = name
        if keep_connections:
            restored_as = await self._keepable_name(checkpoint, tcp)
            # Podman refuses --tcp-established with --name, so the container is restored
            # under its checkpointed name and renamed afterwards.
            options: tuple[str, ...] = ("--tcp-established",)
        else:
            options = (*(("--tcp-close",) if tcp else ()), "--name", name)
        try:
            result = await _invoke(
                self._engine,
                "container restore",
                "container",
                "restore",
                *(("--ignore-volumes",) if workspace is not None else ()),
                "--import",
                str(source),
                *options,
                timeout=self._engine.transfer_timeout,
            )
            try:
                lines = result.stdout.decode("ascii").split()
                identifier = _identifier(lines[-1] if lines else "", "restore")
            except (UnicodeDecodeError, SandboxBackendError) as error:
                raise CommandError(
                    "Podman returned an invalid restored container ID", possibly_accepted=True
                ) from error
        except BaseException as error:
            raise_unknown_allocation(_PRODUCT, f"restored container {restored_as}", error)
        boundary = Boundary(
            identifier,
            restored_as,
            sandbox_id,
            execution_id,
            start_requested=True,
            restore_source=source,
        )
        register(boundary)
        if restored_as != name:
            await self._rename_restored(boundary, name)
        await self._validate(boundary, None)
        self._marks[identifier] = checkpoint.mark
        return boundary

    async def _keepable_name(self, checkpoint: _Checkpoint, tcp: bool) -> str:
        """Check that a restore can keep TCP connections and return the name it reuses."""
        if not tcp:
            raise SandboxCapabilityError(
                "keeping TCP connections needs the crun OCI runtime: runc restores the "
                "network namespace with loopback down, so CRIU cannot reconnect sockets"
            )
        original = checkpoint.name
        if original is None or _CHECKPOINTED_NAME.fullmatch(original) is None:
            raise SandboxArtifactError("checkpoint configuration has no Isolattice container name")
        exists = await _invoke(
            self._engine,
            "checkpointed container check",
            "container",
            "exists",
            original,
            accepted=(0, 1),
        )
        if exists.returncode == 0:
            raise SandboxExecutionError(
                "keeping TCP connections restores under the checkpointed container's name, "
                "which still exists; checkpoint with leave_running=False and wait for the "
                "source execution to be removed first"
            )
        return original

    async def _rename_restored(self, boundary: Boundary, name: str) -> None:
        """Rename a container restored under its checkpointed name to its owned name."""
        try:
            await _invoke(
                self._engine, "restored container rename", "rename", boundary.boundary_id, name
            )
        except BaseException as error:
            # The rename may have happened; learn the actual name so cleanup still matches.
            try:
                inspect = await _invoke(
                    self._engine,
                    "restored container rename check",
                    "container",
                    "inspect",
                    boundary.boundary_id,
                    "--format",
                    "{{json .Name}}",
                )
                actual = json.loads(inspect.stdout)
            except BaseException as failure:
                raise_with_cleanup("Podman restore rename failed", error, failure)
            if actual in (boundary.name, name):
                boundary.name = actual
            raise
        boundary.name = name

    async def _workspace_volume(self) -> str:
        if not self._volume_ready or self._volume is None:
            raise SandboxCapabilityError("this Podman instance has no workspace volume")
        if await self._owned("volume", self._volume) is None:
            raise SandboxBackendError("the owned Podman workspace volume no longer exists")
        return self._volume

    @override
    async def export_workspace(self, request: WorkspaceExportRequest, /) -> None:
        if not isinstance(request, WorkspaceExportRequest):
            raise TypeError("request must be a WorkspaceExportRequest")
        destination = request.destination
        volume = await self._workspace_volume()
        await _invoke(
            self._engine,
            "workspace export",
            "volume",
            "export",
            volume,
            "--output",
            str(destination),
            timeout=self._engine.transfer_timeout,
        )

    @override
    async def import_workspace(self, request: WorkspaceImportRequest, /) -> None:
        if not isinstance(request, WorkspaceImportRequest):
            raise TypeError("request must be a WorkspaceImportRequest")
        source = request.source
        volume = await self._workspace_volume()
        await _invoke(
            self._engine,
            "workspace import",
            "volume",
            "import",
            volume,
            str(source),
            timeout=self._engine.transfer_timeout,
        )

    @override
    async def snapshot_boundary(self, snapshot: BoundarySnapshotRequest, /) -> None:
        boundary = snapshot.boundary
        destination = snapshot.destination
        data = await self._inspect(boundary)
        if _mapping(data.get("State"), "container state").get("Status") != "running":
            raise SandboxExecutionError("only a running Podman container can be snapshotted")
        await _invoke(self._engine, "container pause", "pause", boundary.boundary_id)
        failure: BaseException | None = None
        try:
            data = await self._inspect(boundary)
            if _mapping(data.get("State"), "container state").get("Status") != "paused":
                raise SandboxBackendError("Podman did not pause the container for its snapshot")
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
                raise SandboxBackendError("Podman did not write the container snapshot")
        except BaseException as error:
            failure = error
        resume = await settle(asyncio.create_task(self._resume(boundary)))
        raise_combined(
            "Podman container snapshot and resume failed",
            failure,
            resume.error,
            resume.interrupted,
        )

    @override
    async def boundary_usage(self, boundary: Boundary) -> ResourceUsage:
        if self._engine.cgroup_version != "v2":
            raise SandboxCapabilityError("Podman resource usage requires a cgroup v2 engine")
        result = await _invoke(
            self._engine,
            "container stats",
            "stats",
            "--no-stream",
            "--no-reset",
            "--format",
            "{{json .}}",
            "--",
            boundary.boundary_id,
        )
        stats = _object(result.stdout, "container stats")
        if stats.get("ContainerID") != boundary.boundary_id:
            raise SandboxBackendError("Podman reported statistics for a different container")
        values: dict[str, int] = {}
        for key in ("MemUsage", "CPUNano", "PIDs"):
            value = stats.get(key)
            if type(value) is not int or value < 0:
                raise SandboxBackendError(f"Podman reported an invalid {key}")
            values[key] = value
        return ResourceUsage(
            memory_bytes=values["MemUsage"],
            cpu_seconds=values["CPUNano"] / 1e9,
            processes=values["PIDs"],
        )

    @override
    async def artifact_environment(self) -> Mapping[str, str]:
        if self._environment is None:
            result = await _invoke(self._engine, "artifact environment", "info", "--format", "json")
            info = _object(result.stdout, "artifact environment")
            host = _mapping(info.get("host"), "host")
            runtime = _mapping(host.get("ociRuntime"), "OCI runtime")
            version = _mapping(info.get("version"), "engine version")
            values = {
                "podman.version": version.get("Version"),
                "host.arch": host.get("arch"),
                "host.kernel": host.get("kernel"),
                "oci.runtime": runtime.get("name"),
                "oci.version": str(runtime.get("version", "")).split("\n", 1)[0],
            }
            environment = {"image.id": self._image_id}
            for key, value in values.items():
                if not isinstance(value, str) or not value or len(value) > 200:
                    raise SandboxBackendError(f"Podman reported an invalid {key}")
                environment[key] = value
            self._environment = environment
        return dict(self._environment)

    @override
    async def check_restore_environment(self, request: RestoreEnvironmentRequest, /) -> None:
        if not isinstance(request, RestoreEnvironmentRequest):
            raise TypeError("request must be a RestoreEnvironmentRequest")
        recorded = request.recorded
        if not recorded:
            # Manifests published before environment recording carry nothing to compare.
            return
        current = await self.artifact_environment()
        problems = _environment_conflicts(recorded, current)
        if problems:
            raise SandboxArtifactError(
                "checkpoint was captured in an incompatible environment: " + "; ".join(problems)
            )

    @override
    async def pause_boundary(self, boundary: Boundary) -> None:
        if not _can_pause(self._engine):
            raise SandboxCapabilityError(_pause_evidence(True, self._engine).detail)
        data = await self._inspect(boundary)
        if _mapping(data.get("State"), "container state").get("Status") != "running":
            raise SandboxExecutionError("only a running Podman container can be paused")
        # Recorded first so termination resumes a container whose pause was interrupted.
        self._paused.add(boundary.boundary_id)
        try:
            await _invoke(self._engine, "container pause", "pause", boundary.boundary_id)
            data = await self._inspect(boundary)
            if _mapping(data.get("State"), "container state").get("Status") != "paused":
                raise SandboxBackendError("Podman did not pause the container")
        except BaseException as error:
            resume = await settle(asyncio.create_task(self._resume(boundary)))
            if resume.error is None:
                self._paused.discard(boundary.boundary_id)
            raise_with_cleanup(
                "Podman pause and resume failed", error, resume.error, resume.interrupted
            )

    @override
    async def resume_boundary(self, boundary: Boundary) -> None:
        await self._resume(boundary)
        data = await self._inspect(boundary)
        if _mapping(data.get("State"), "container state").get("Status") == "paused":
            raise SandboxBackendError("Podman did not resume the container")
        self._paused.discard(boundary.boundary_id)

    async def _resume(self, boundary: Boundary) -> None:
        try:
            await _invoke(self._engine, "container unpause", "unpause", boundary.boundary_id)
        except SandboxBackendError:
            # A concurrent stop may already have ended the paused workload.
            if not await _PodmanDriver(self._engine, self, boundary).exists():
                return
            state = _mapping((await self._inspect(boundary)).get("State"), "container state")
            if state.get("Status") == "paused":
                raise

    @override
    async def import_root(self, request: RootImportRequest, /) -> None:
        if not isinstance(request, RootImportRequest):
            raise TypeError("request must be a RootImportRequest")
        source = request.source
        if self._sandbox_id is None or self._import_attempted:
            raise SandboxBackendError("this Podman session cannot import another root snapshot")
        if self._recovery is not None:
            await self._recovery.record_resource(RecoveryResource("image-intent", "snapshot"))
        self._import_attempted = True
        self._import_pending = True
        labels = ["--change", f"LABEL={_OWNER_LABEL}={self._sandbox_id}"]
        if self._recovery is not None:
            token = self._recovery.resource_token(RecoveryResource("image", "snapshot"))
            labels.extend(("--change", f"LABEL={_ALLOCATION_LABEL}={token}"))
        try:
            result = await _invoke(
                self._engine,
                "root snapshot import",
                "import",
                "--quiet",
                *labels,
                str(source),
                timeout=self._engine.transfer_timeout,
            )
            lines = result.stdout.decode("ascii", "replace").split()
            identifier = _identifier(
                lines[-1].removeprefix("sha256:") if lines else "", "root snapshot import"
            )
        except BaseException as error:
            if isinstance(error, CommandError) and not error.possibly_accepted:
                self._import_attempted = False
                self._import_pending = False
            raise_unknown_allocation(_PRODUCT, "snapshot image", error)
        self._imported_image_id = identifier
        self._import_pending = False
        inspect = await _invoke(
            self._engine,
            "imported image inspection",
            "image",
            "inspect",
            identifier,
            "--format",
            "{{json .}}",
        )
        data = _object(inspect.stdout, "imported image inspection")
        labels = _mapping(data.get("Labels"), "imported image labels")
        if (
            data.get("Id") != identifier
            or labels.get(_OWNER_LABEL) != self._sandbox_id
            or (
                self._recovery is not None
                and labels.get(_ALLOCATION_LABEL)
                != self._recovery.resource_token(RecoveryResource("image", "snapshot"))
            )
        ):
            raise SandboxBackendError("Podman did not create an owned image from the snapshot")
        self._image_id = identifier

    async def _owned_images(self) -> list[str]:
        result = await _invoke(
            self._engine,
            "owned image listing",
            "image",
            "ls",
            "--all",
            "--no-trunc",
            "--quiet",
            "--filter",
            f"label={_OWNER_LABEL}={self._sandbox_id}",
        )
        return [
            _identifier(line.removeprefix("sha256:"), "owned image listing")
            for line in result.stdout.decode("ascii", "replace").split()
        ]

    async def _remove_imported_images(self) -> None:
        identifier = self._imported_image_id
        if identifier is None:
            raise TerminationVerificationError("the original Podman snapshot image ID is missing")
        if set(await self._owned_images()) - {identifier}:
            raise TerminationVerificationError("Podman found an unrecorded owned snapshot image")

        async def exists() -> bool:
            result = await _invoke(
                self._engine,
                "imported image existence check",
                "image",
                "exists",
                identifier,
                accepted=(0, 1),
            )
            return result.returncode == 0

        if not await exists():
            return
        inspect = await _invoke(
            self._engine,
            "imported image inspection",
            "image",
            "inspect",
            identifier,
            "--format",
            "{{json .}}",
        )
        data = _object(inspect.stdout, "imported image inspection")
        labels = _mapping(data.get("Labels"), "imported image labels")
        if (
            data.get("Id") != identifier
            or labels.get(_OWNER_LABEL) != self._sandbox_id
            or (
                self._recovery is not None
                and labels.get(_ALLOCATION_LABEL)
                != self._recovery.resource_token(RecoveryResource("image", "snapshot"))
            )
        ):
            raise TerminationVerificationError("Podman snapshot image identity is ambiguous")
        await _invoke(self._engine, "owned image removal", "image", "rm", identifier)
        if await exists():
            raise TerminationVerificationError("an owned Podman snapshot image still exists")

    @override
    async def terminate(self, termination: BoundaryTerminationRequest, /) -> TerminationReport:
        boundary = termination.boundary
        policy = termination.policy
        force_requested = termination.force_requested
        thaw: BaseException | None = None
        if boundary.boundary_id in self._paused:
            # A frozen workload cannot handle SIGTERM, so graceful termination needs a resume.
            try:
                await self._resume(boundary)
                self._paused.discard(boundary.boundary_id)
            except SandboxError as error:
                thaw = error
        try:
            report = await terminate_boundary(
                DriverTerminationRequest(
                    _PodmanDriver(self._engine, self, boundary),
                    policy,
                    force_requested,
                    progress=boundary.termination_progress,
                )
            )
        except BaseException as error:
            raise_with_cleanup("Podman resume and termination failed", error, thaw)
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


class _PodmanDriver(TerminationDriver):
    signal_releases = False

    def __init__(self, engine: _Engine, session: _PodmanSession, boundary: Boundary) -> None:
        self._engine = engine
        self._session = session
        self._boundary = boundary
        self.boundary_id = boundary.boundary_id
        self.start_requested = boundary.start_requested

    @override
    async def observe(self) -> Observation:
        exists = await self.exists()
        if not exists:
            return Observation(BoundaryState.ABSENT)
        data = await self._session._inspect(self._boundary)
        state = _mapping(data.get("State"), "container state")
        status = state.get("Status")
        if status == "created" and state.get("Running") is False and state.get("Pid") == 0:
            return Observation(BoundaryState.CREATED)
        if status in ("running", "paused", "stopping") or state.get("Running") is True:
            return Observation(BoundaryState.RUNNING)
        if status == "exited" and state.get("Running") is False and state.get("Pid") == 0:
            code = state.get("ExitCode")
            if type(code) is int:
                return Observation(BoundaryState.EXITED, code)
        # A checkpoint without --leave-running stops the tree but keeps the last Pid.
        if (
            status == "exited"
            and state.get("Running") is False
            and state.get("Checkpointed") is True
            and type(state.get("ExitCode")) is int
        ):
            return Observation(BoundaryState.EXITED, state["ExitCode"])
        return Observation(
            BoundaryState.UNKNOWN,
            detail=f"Podman returned an uncertain container state ({str(status)[:40]})",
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
        await _invoke(self._engine, "container removal", "rm", self.boundary_id)

    @override
    async def exists(self) -> bool:
        result = await _invoke(
            self._engine,
            "container existence check",
            "container",
            "exists",
            self.boundary_id,
            accepted=(0, 1),
        )
        return result.returncode == 0
