"""Immutable configuration, capability and execution records."""

from __future__ import annotations

import base64
import binascii
import ipaddress
import json
import math
import re
import time
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import PurePosixPath, PureWindowsPath
from types import MappingProxyType
from typing import Literal

_ENVIRONMENT_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")
_MAX_ENVIRONMENT_BYTES = 64 * 1024
# Windows strips trailing dots from path components and reserves device names.
_ARTIFACT_KEY_SEGMENT = re.compile(r"[A-Za-z0-9_](?:[A-Za-z0-9._-]*[A-Za-z0-9_-])?\Z")
_RESERVED_DEVICE = re.compile(r"(?:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\..*)?\Z", re.IGNORECASE)
_ARTIFACT_PREFIX = re.compile(r"[A-Za-z0-9._/-]*")
MAX_ARTIFACT_KEY_LENGTH = 512
MAX_MANIFEST_BYTES = 64 * 1024
MANIFEST_SUFFIX = ".manifest.json"
_MANIFEST_FIELDS = frozenset(
    {"kind", "backend", "format", "archive", "sha256", "size", "created_at"}
)
_SIGNATURE_FIELDS = frozenset({"algorithm", "key_id", "value"})
_METADATA_KEY = re.compile(r"[a-z0-9][a-z0-9_.-]{0,63}\Z")
MAX_MANIFEST_METADATA = 32
_MAX_METADATA_VALUE = 256
_MAX_SIGNATURE_BYTES = 16 * 1024
_SIGNATURE_ALGORITHM = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,63}\Z")


def validate_artifact_key(key: object) -> str:
    """Return ``key`` when it is a portable artifact key, otherwise raise.

    Keys are ``/``-separated segments of ASCII letters, digits, ``.``, ``_`` and
    ``-``. A segment never starts with ``.`` or ``-``, so keys cannot traverse,
    hide partial files or collide with the manifest suffix. A segment never ends
    with ``.`` and is never a Windows device name such as ``CON`` or ``nul.txt``,
    so the same key names the same object on every store and host.

    Args:
        key: The candidate key.

    Returns:
        The validated key.

    Raises:
        TypeError: If ``key`` is not a string.
        ValueError: If ``key`` is empty, too long or has an unsafe segment.
    """
    if not isinstance(key, str):
        raise TypeError("artifact key must be a string")
    if not key or len(key) > MAX_ARTIFACT_KEY_LENGTH:
        raise ValueError(f"artifact key must have 1 to {MAX_ARTIFACT_KEY_LENGTH} characters")
    if any(
        _ARTIFACT_KEY_SEGMENT.match(segment) is None or _RESERVED_DEVICE.match(segment)
        for segment in key.split("/")
    ):
        raise ValueError(f"artifact key {key!r} has an empty or unsafe segment")
    if key.endswith(MANIFEST_SUFFIX):
        raise ValueError(f"artifact key must not end with {MANIFEST_SUFFIX!r}")
    return key


def _positive_number(value: object, name: str, *, zero: bool = False) -> None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{name} must be a number")
    if not math.isfinite(value) or value < 0 or (not zero and value == 0):
        condition = "nonnegative" if zero else "positive"
        raise ValueError(f"{name} must be finite and {condition}")


def _positive_integer(value: object, name: str, *, zero: bool = False) -> None:
    if type(value) is not int:
        raise TypeError(f"{name} must be an integer")
    if value < 0 or (not zero and value == 0):
        condition = "nonnegative" if zero else "positive"
        raise ValueError(f"{name} must be {condition}")


class CapabilityState(StrEnum):
    """How completely a backend enforces a capability on this host."""

    SUPPORTED = "supported"
    LIMITED = "limited"
    UNSUPPORTED = "unsupported"


class Capability(StrEnum):
    """A security or lifecycle guarantee that a backend can enforce."""

    FILESYSTEM_ISOLATION = "filesystem_isolation"
    NETWORK_ISOLATION = "network_isolation"
    NETWORK_ALLOWLIST = "network_allowlist"
    PROCESS_ISOLATION = "process_isolation"
    VERIFIED_TERMINATION = "verified_termination"
    ENVIRONMENT_ISOLATION = "environment_isolation"
    RESOURCE_LIMITS = "resource_limits"
    MEMORY_LIMIT = "memory_limit"
    CPU_LIMIT = "cpu_limit"
    PROCESS_LIMIT = "process_limit"
    SNAPSHOTS = "snapshots"
    CHECKPOINTS = "checkpoints"
    INSTANCE_LIMITS = "instance_limits"
    DISK_LIMIT = "disk_limit"
    WORKSPACE = "workspace"
    PAUSE = "pause"
    BIND_MOUNTS = "bind_mounts"
    RESOURCE_MONITORING = "resource_monitoring"


DISABLEABLE_CAPABILITIES = frozenset(
    {Capability.SNAPSHOTS, Capability.CHECKPOINTS, Capability.PAUSE}
)
"""Optional facilities a policy may disable; disabling never widens access."""


@dataclass(frozen=True, slots=True)
class CapabilityEvidence:
    """The discovered enforcement state of one capability and its evidence."""

    state: CapabilityState
    detail: str


@dataclass(frozen=True, slots=True)
class BackendReport:
    """The result of probing one backend: availability, capabilities and limits."""

    name: str
    available: bool
    capabilities: Mapping[Capability, CapabilityEvidence]
    limitations: tuple[str, ...] = ()
    error: str | None = None
    observed_at: float = field(default_factory=time.time)
    """Wall-clock time (``time.time()``) at which the evidence was gathered."""

    def __post_init__(self) -> None:
        object.__setattr__(self, "capabilities", MappingProxyType(dict(self.capabilities)))
        if isinstance(self.observed_at, bool) or not isinstance(self.observed_at, (int, float)):
            raise TypeError("observed_at must be a number")
        if not math.isfinite(self.observed_at) or self.observed_at < 0:
            raise ValueError("observed_at must be a finite, nonnegative timestamp")

    def age(self, *, now: float | None = None) -> float:
        """Return the evidence age in seconds; negative when observed in the future."""
        return (time.time() if now is None else now) - self.observed_at

    def is_fresh(self, freshness: EvidenceFreshness, /) -> bool:
        """Whether the evidence is at most ``max_age`` seconds old and not from the future.

        A report stamped more than one second in the future is never fresh, because
        a skewed or forged clock must not extend the validity of evidence.
        """
        if not isinstance(freshness, EvidenceFreshness):
            raise TypeError("freshness must be an EvidenceFreshness")
        age = self.age(now=freshness.now)
        return -1.0 <= age <= freshness.max_age


@dataclass(frozen=True, slots=True)
class EvidenceFreshness:
    """A freshness bound for discovery evidence.

    Attributes:
        max_age: The oldest acceptable evidence, in seconds; positive and finite.
        now: The reference wall-clock time; ``None`` uses ``time.time()``.
    """

    max_age: float
    now: float | None = None

    def __post_init__(self) -> None:
        _positive_number(self.max_age, "max_age")
        if self.now is not None and (
            isinstance(self.now, bool)
            or not isinstance(self.now, (int, float))
            or not math.isfinite(self.now)
        ):
            raise TypeError("now must be a finite number or None")


class NetworkAccess(StrEnum):
    """The network access a sandbox policy requests.

    ``ALLOWLIST`` permits egress only to the ``SandboxPolicy.egress_allowlist``
    destinations and denies all ingress; backends that cannot verify that
    enforcement reject it.
    """

    NONE = "none"
    ENABLED = "enabled"
    ALLOWLIST = "allowlist"


class TransportProtocol(StrEnum):
    """The transport protocol of an egress allowlist rule."""

    TCP = "TCP"
    UDP = "UDP"
    SCTP = "SCTP"


@dataclass(frozen=True, slots=True)
class EgressRule:
    """One permitted egress destination: an IP network and optional ports.

    Destinations are literal IP networks in CIDR form; host names are not
    resolved because a name can map to different addresses at enforcement time.
    An empty ``ports`` tuple permits every port of ``protocol``.
    """

    cidr: str
    ports: tuple[int, ...] = ()
    protocol: TransportProtocol = TransportProtocol.TCP

    def __post_init__(self) -> None:
        if not isinstance(self.cidr, str):
            raise TypeError("cidr must be a string")
        try:
            network = ipaddress.ip_network(self.cidr, strict=True)
        except ValueError as error:
            raise ValueError(f"cidr {self.cidr!r} is not a canonical IP network") from error
        object.__setattr__(self, "cidr", str(network))
        if isinstance(self.ports, (str, bytes)) or not isinstance(self.ports, (tuple, list)):
            raise TypeError("ports must be a sequence of integers")
        ports = tuple(self.ports)
        for port in ports:
            if type(port) is not int or not 1 <= port <= 65535:
                raise ValueError("ports must be integers from 1 to 65535")
        if len(set(ports)) != len(ports):
            raise ValueError("ports must not repeat")
        object.__setattr__(self, "ports", ports)
        if not isinstance(self.protocol, TransportProtocol):
            raise TypeError("protocol must be a TransportProtocol")


MAX_BIND_MOUNTS = 16
_MOUNT_FORBIDDEN_CHARACTERS = frozenset('\0\n\r,"')
_RESERVED_MOUNT_TARGETS = tuple(
    PurePosixPath(path)
    for path in ("/proc", "/sys", "/dev", "/tmp", "/run", "/workspace")  # noqa: S108 - reserved sandbox paths
)


def _host_path_is_absolute(path: str) -> bool:
    if path.startswith("/"):
        return True
    windows = PureWindowsPath(path)
    return bool(windows.drive) and bool(windows.root) and not path.startswith("\\\\")


@dataclass(frozen=True, slots=True)
class BindMount:
    """A host directory or file exposed inside the sandbox at ``target``.

    Mounts are read-only, ``nosuid``, ``nodev`` and ``noexec`` unless stated
    otherwise. The source must be an absolute host path; the backend resolves
    symbolic links, refuses sockets, devices and filesystem roots, and verifies
    the engine applied exactly the requested mounts before any workload runs.

    Args:
        source: Absolute host path of an existing directory or regular file.
        target: Absolute path inside the sandbox. ``/``, ``/proc``, ``/sys``,
            ``/dev``, ``/tmp``, ``/run``, ``/workspace`` and paths below them are
            reserved.
        read_only: Mount read-only. A writable mount lets the workload modify host
            files, so it must be requested explicitly.
        executable: Allow executing files from the mount.
    """

    source: str
    target: str
    read_only: bool = True
    executable: bool = False

    def __post_init__(self) -> None:
        for name in ("source", "target"):
            value = getattr(self, name)
            if not isinstance(value, str):
                raise TypeError(f"mount {name} must be a string")
            if not value or len(value) > 4096 or _MOUNT_FORBIDDEN_CHARACTERS & set(value):
                raise ValueError(
                    f"mount {name} must be 1 to 4096 characters without NUL, newlines, "
                    "commas or quotes"
                )
        if not _host_path_is_absolute(self.source):
            raise ValueError("mount source must be an absolute host path")
        target = PurePosixPath(self.target)
        if not self.target.startswith("/") or ".." in target.parts or str(target) != self.target:
            raise ValueError("mount target must be a normalized absolute path without '..'")
        if target == PurePosixPath("/") or any(
            target == reserved or target.is_relative_to(reserved)
            for reserved in _RESERVED_MOUNT_TARGETS
        ):
            raise ValueError(f"mount target {self.target} is reserved by the sandbox")
        if type(self.read_only) is not bool or type(self.executable) is not bool:
            raise TypeError("mount read_only and executable must be bools")


@dataclass(frozen=True, slots=True)
class TerminationPolicy:
    """Bounded attempts and deadlines for verified process-tree termination."""

    attempts: int = 3
    graceful_timeout: float = 5.0
    force_timeout: float = 2.0
    verification_interval: float = 0.5
    retry_delay: float = 1.0
    total_timeout: float = 60.0
    cleanup_deadline: float = 90.0

    def __post_init__(self) -> None:
        _positive_integer(self.attempts, "attempts")
        _positive_number(self.graceful_timeout, "graceful_timeout", zero=True)
        _positive_number(self.force_timeout, "force_timeout")
        _positive_number(self.verification_interval, "verification_interval")
        _positive_number(self.retry_delay, "retry_delay", zero=True)
        _positive_number(self.total_timeout, "total_timeout")
        _positive_number(self.cleanup_deadline, "cleanup_deadline")


@dataclass(frozen=True, slots=True)
class ResourceBudget:
    """An aggregate budget shared by every concurrent execution of one instance."""

    memory_bytes: int | None = None
    cpu_cores: float | None = None
    process_limit: int | None = None

    def __post_init__(self) -> None:
        if self.memory_bytes is not None:
            _positive_integer(self.memory_bytes, "memory_bytes")
        if self.cpu_cores is not None:
            _positive_number(self.cpu_cores, "cpu_cores")
        if self.process_limit is not None:
            _positive_integer(self.process_limit, "process_limit")
        if self.memory_bytes is None and self.cpu_cores is None and self.process_limit is None:
            raise ValueError("a resource budget must set at least one limit")


@dataclass(frozen=True, slots=True)
class SandboxPolicy:
    """Explicit policy; every requested budget is enforced or the request is rejected."""

    network: NetworkAccess = NetworkAccess.NONE
    egress_allowlist: tuple[EgressRule, ...] = ()
    read_only_root: bool = True
    memory_bytes: int | None = None
    cpu_cores: float | None = None
    process_limit: int | None = None
    instance_budget: ResourceBudget | None = None
    scratch_bytes: int | None = None
    scratch_inodes: int | None = None
    workspace: bool = False
    required_capabilities: tuple[Capability, ...] = ()
    execution_timeout: float = 30.0
    startup_timeout: float = 120.0
    max_concurrent_executions: int = 4
    output_queue_chunks: int = 16
    stdout_limit: int = 1024 * 1024
    stderr_limit: int = 1024 * 1024
    termination: TerminationPolicy = field(default_factory=TerminationPolicy)
    mounts: tuple[BindMount, ...] = ()
    egress_proxy: str | None = None
    preferred_capabilities: tuple[Capability, ...] = ()
    accept_unmet_preferences: bool = False
    disabled_capabilities: tuple[Capability, ...] = ()
    workspace_bytes: int | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.network, NetworkAccess):
            raise TypeError("network must be a NetworkAccess")
        if isinstance(self.egress_allowlist, (str, bytes)) or not isinstance(
            self.egress_allowlist, (tuple, list)
        ):
            raise TypeError("egress_allowlist must be a sequence of EgressRule")
        rules = tuple(self.egress_allowlist)
        if not all(isinstance(rule, EgressRule) for rule in rules):
            raise TypeError("egress_allowlist must contain EgressRule values")
        if len(set(rules)) != len(rules):
            raise ValueError("egress_allowlist must not repeat a rule")
        if (self.network is NetworkAccess.ALLOWLIST) != bool(rules):
            raise ValueError(
                "network=ALLOWLIST requires a nonempty egress_allowlist, and an "
                "egress_allowlist requires network=ALLOWLIST"
            )
        object.__setattr__(self, "egress_allowlist", rules)
        if type(self.read_only_root) is not bool:
            raise TypeError("read_only_root must be a bool")
        if self.memory_bytes is not None:
            _positive_integer(self.memory_bytes, "memory_bytes")
        if self.cpu_cores is not None:
            _positive_number(self.cpu_cores, "cpu_cores")
        if self.process_limit is not None:
            _positive_integer(self.process_limit, "process_limit")
        if self.instance_budget is not None and not isinstance(
            self.instance_budget, ResourceBudget
        ):
            raise TypeError("instance_budget must be a ResourceBudget")
        if self.scratch_bytes is not None:
            _positive_integer(self.scratch_bytes, "scratch_bytes")
        if self.scratch_inodes is not None:
            _positive_integer(self.scratch_inodes, "scratch_inodes")
            if self.scratch_bytes is None:
                raise ValueError("scratch_inodes caps the scratch space; set scratch_bytes too")
        if type(self.workspace) is not bool:
            raise TypeError("workspace must be a bool")
        if self.workspace_bytes is not None:
            _positive_integer(self.workspace_bytes, "workspace_bytes")
            if not self.workspace:
                raise ValueError("workspace_bytes caps the workspace; set workspace=True too")
        if not all(isinstance(item, Capability) for item in self.required_capabilities):
            raise TypeError("required_capabilities must contain Capability values")
        object.__setattr__(self, "required_capabilities", tuple(self.required_capabilities))
        for capability, configured in (
            (Capability.NETWORK_ALLOWLIST, self.network is NetworkAccess.ALLOWLIST),
            (Capability.INSTANCE_LIMITS, self.instance_budget is not None),
            (
                Capability.DISK_LIMIT,
                self.scratch_bytes is not None or self.workspace_bytes is not None,
            ),
            (Capability.WORKSPACE, self.workspace),
            (Capability.SNAPSHOTS, self.workspace or not self.read_only_root),
        ):
            if capability in self.required_capabilities and not configured:
                raise ValueError(
                    f"required capability {capability.value} needs its explicit policy setting"
                )
        _positive_number(self.execution_timeout, "execution_timeout")
        _positive_number(self.startup_timeout, "startup_timeout")
        _positive_integer(self.max_concurrent_executions, "max_concurrent_executions")
        _positive_integer(self.output_queue_chunks, "output_queue_chunks")
        _positive_integer(self.stdout_limit, "stdout_limit", zero=True)
        _positive_integer(self.stderr_limit, "stderr_limit", zero=True)
        if not isinstance(self.termination, TerminationPolicy):
            raise TypeError("termination must be a TerminationPolicy")
        self._check_mounts()
        if self.egress_proxy is not None:
            _check_egress_proxy(self.egress_proxy, self.network, rules)
        self._check_preferences()

    def _check_preferences(self) -> None:
        sets: dict[str, tuple[Capability, ...]] = {}
        for name in ("preferred_capabilities", "disabled_capabilities"):
            value = getattr(self, name)
            if isinstance(value, (str, bytes)) or not isinstance(value, (tuple, list)):
                raise TypeError(f"{name} must be a sequence of Capability values")
            items = tuple(value)
            if not all(isinstance(item, Capability) for item in items):
                raise TypeError(f"{name} must contain Capability values")
            if len(set(items)) != len(items):
                raise ValueError(f"{name} must not repeat a capability")
            object.__setattr__(self, name, items)
            sets[name] = items
        if type(self.accept_unmet_preferences) is not bool:
            raise TypeError("accept_unmet_preferences must be a bool")
        preferred = set(sets["preferred_capabilities"])
        disabled = set(sets["disabled_capabilities"])
        required = set(self.required_capabilities)
        if preferred & required:
            raise ValueError("a capability cannot be both required and preferred")
        if not disabled <= DISABLEABLE_CAPABILITIES:
            names = ", ".join(sorted(item.value for item in disabled - DISABLEABLE_CAPABILITIES))
            raise ValueError(
                f"only snapshots, checkpoints and pause can be disabled, not {names}; "
                "disabling an isolation guarantee would be ambiguous"
            )
        if disabled & (required | preferred):
            raise ValueError("a disabled capability cannot also be required or preferred")

    def _check_mounts(self) -> None:
        if isinstance(self.mounts, (str, bytes)) or not isinstance(self.mounts, (tuple, list)):
            raise TypeError("mounts must be a sequence of BindMount")
        mounts = tuple(self.mounts)
        if not all(isinstance(mount, BindMount) for mount in mounts):
            raise TypeError("mounts must contain BindMount values")
        if len(mounts) > MAX_BIND_MOUNTS:
            raise ValueError(f"at most {MAX_BIND_MOUNTS} mounts are supported")
        targets = [PurePosixPath(mount.target) for mount in mounts]
        for index, target in enumerate(targets):
            for other in targets[index + 1 :]:
                if target.is_relative_to(other) or other.is_relative_to(target):
                    raise ValueError("mount targets must be distinct and must not nest")
        object.__setattr__(self, "mounts", mounts)
        if mounts and Capability.BIND_MOUNTS not in self.required_capabilities:
            # Every backend refuses an unsupported required capability, so a mount
            # can never be silently ignored.
            object.__setattr__(
                self,
                "required_capabilities",
                (*self.required_capabilities, Capability.BIND_MOUNTS),
            )
        elif not mounts and Capability.BIND_MOUNTS in self.required_capabilities:
            raise ValueError("required capability bind_mounts needs its explicit policy setting")


_PROXY_URL = re.compile(
    r"(?P<scheme>http|socks5)://(?P<host>\[[0-9A-Fa-f:.]+\]|[0-9.]+):(?P<port>[0-9]{1,5})\Z"
)


def _check_egress_proxy(
    proxy: object, network: NetworkAccess, rules: tuple[EgressRule, ...]
) -> None:
    if not isinstance(proxy, str):
        raise TypeError("egress_proxy must be a string")
    match = _PROXY_URL.fullmatch(proxy)
    if match is None:
        raise ValueError(
            "egress_proxy must be http://IP:PORT or socks5://IP:PORT with a literal IP address"
        )
    try:
        address = ipaddress.ip_address(match["host"].strip("[]"))
    except ValueError as error:
        raise ValueError("egress_proxy host must be a literal IP address") from error
    port = int(match["port"])
    if not 1 <= port <= 65535:
        raise ValueError("egress_proxy port must be from 1 to 65535")
    if network is not NetworkAccess.ALLOWLIST:
        raise ValueError("egress_proxy requires network=ALLOWLIST so direct egress is denied")
    if not any(
        rule.protocol is TransportProtocol.TCP
        and address in ipaddress.ip_network(rule.cidr)
        and (not rule.ports or port in rule.ports)
        for rule in rules
    ):
        raise ValueError("egress_allowlist must permit TCP to the egress_proxy address and port")


PROXY_ENVIRONMENT = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
)


@dataclass(frozen=True, slots=True, kw_only=True)
class SandboxCreateRequest:
    """Policy and optional artifact keys for one sandbox admission."""

    policy: SandboxPolicy | None = None
    workspace_snapshot: str | None = None
    container_snapshot: str | None = None

    def __post_init__(self) -> None:
        if self.policy is not None and not isinstance(self.policy, SandboxPolicy):
            raise TypeError("policy must be a SandboxPolicy or None")
        for key in (self.workspace_snapshot, self.container_snapshot):
            if key is not None:
                validate_artifact_key(key)


@dataclass(frozen=True, slots=True)
class CheckpointRequest:
    """Artifact key and whether to leave the checkpointed execution running."""

    key: str
    leave_running: bool = True

    def __post_init__(self) -> None:
        validate_artifact_key(self.key)
        if not isinstance(self.leave_running, bool):
            raise TypeError("leave_running must be a bool")


@dataclass(frozen=True, slots=True)
class CheckpointRestoreRequest:
    """Verified checkpoint to restore, with optional timeout and TCP retention."""

    key: str
    timeout: float | None = None
    keep_connections: bool = False

    def __post_init__(self) -> None:
        validate_artifact_key(self.key)
        if self.timeout is not None:
            _positive_number(self.timeout, "timeout")
        if not isinstance(self.keep_connections, bool):
            raise TypeError("keep_connections must be a bool")


@dataclass(frozen=True, slots=True)
class SnapshotRequest:
    """A cold workspace snapshot to publish from an idle sandbox instance.

    Attributes:
        key: A new artifact key; see :func:`validate_artifact_key`.
    """

    key: str

    def __post_init__(self) -> None:
        validate_artifact_key(self.key)


@dataclass(frozen=True, slots=True)
class ContainerSnapshotRequest:
    """A pause-consistent root-filesystem snapshot of one running execution.

    Attributes:
        key: A new artifact key; see :func:`validate_artifact_key`.
    """

    key: str

    def __post_init__(self) -> None:
        validate_artifact_key(self.key)


@dataclass(frozen=True, slots=True)
class CancellationRequest:
    """How to cancel one execution.

    Attributes:
        force: Skip the graceful stop signal and force-terminate the boundary at
            once. Either way, cancellation returns only after termination is verified.
    """

    force: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.force, bool):
            raise TypeError("force must be a bool")


@dataclass(frozen=True, slots=True)
class ArtifactListRequest:
    """Which complete artifacts to list.

    Attributes:
        prefix: Only keys that start with this text are listed; empty lists every
            key. It uses the artifact-key alphabet (ASCII letters, digits, ``.``,
            ``_``, ``-`` and ``/``) and is at most the maximum key length, so it
            never matches anything a valid key could not.
    """

    prefix: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.prefix, str):
            raise TypeError("prefix must be a string")
        if len(self.prefix) > MAX_ARTIFACT_KEY_LENGTH:
            raise ValueError(f"prefix must have at most {MAX_ARTIFACT_KEY_LENGTH} characters")
        if _ARTIFACT_PREFIX.fullmatch(self.prefix) is None:
            raise ValueError("prefix may contain only ASCII letters, digits, '.', '_', '-' and '/'")


@dataclass(frozen=True, slots=True)
class ArtifactExistenceRequest:
    """An artifact key whose complete publication to check for.

    Attributes:
        key: The artifact key; see :func:`validate_artifact_key`.
    """

    key: str

    def __post_init__(self) -> None:
        validate_artifact_key(self.key)


@dataclass(frozen=True, slots=True)
class ArtifactDeletionRequest:
    """An artifact, and its manifest, to delete from the configured store.

    Attributes:
        key: The artifact key; see :func:`validate_artifact_key`.
    """

    key: str

    def __post_init__(self) -> None:
        validate_artifact_key(self.key)


def _arguments(value: object, name: str) -> tuple[str, ...]:
    if not isinstance(value, (tuple, list)):
        raise TypeError(f"{name} must be a tuple or list of strings")
    args: list[str] = []
    for arg in value:
        if not isinstance(arg, str):
            raise TypeError(f"{name} must contain only strings")
        if "\0" in arg:
            raise ValueError(f"{name} must not contain NUL")
        args.append(arg)
    return tuple(args)


def _executable(value: object) -> None:
    if not isinstance(value, str):
        raise TypeError("executable must be a string")
    if not value or value.startswith("-") or "\0" in value:
        raise ValueError("executable must be nonempty and must not start with '-' or contain NUL")


def _execution_environment(
    stdin: bytes | None, environment: Mapping[str, str], cwd: str, timeout: float | None
) -> Mapping[str, str]:
    if stdin is not None and not isinstance(stdin, bytes):
        raise TypeError("stdin must be bytes or None")
    if not isinstance(environment, Mapping):
        raise TypeError("environment must be a mapping")
    copied = dict(environment)
    size = 0
    for key, value in copied.items():
        if not isinstance(key, str) or not isinstance(value, str):
            raise TypeError("environment names and values must be strings")
        if _ENVIRONMENT_NAME.fullmatch(key) is None:
            raise ValueError("environment names must use portable identifier syntax")
        if any(char in value for char in ("\0", "\r", "\n")):
            raise ValueError("environment values must not contain NUL or line breaks")
        size += len(f"{key}={value}\n".encode())
    if size > _MAX_ENVIRONMENT_BYTES:
        raise ValueError("environment exceeds the 64 KiB backend input limit")
    if not isinstance(cwd, str):
        raise TypeError("cwd must be a string")
    path = PurePosixPath(cwd)
    if "\0" in cwd or not path.is_absolute() or ".." in path.parts:
        raise ValueError("cwd must be an absolute container path without NUL or '..'")
    if timeout is not None:
        _positive_number(timeout, "timeout")
    return MappingProxyType(copied)


@dataclass(frozen=True, slots=True, kw_only=True)
class _InlineExecutionRequest:
    interpreter: str
    args: tuple[str, ...] = ()
    stdin: bytes | None = None
    environment: Mapping[str, str] = field(default_factory=dict)
    cwd: str = "/"
    timeout: float | None = None

    def _validate(self, source: str) -> None:
        if not isinstance(source, str):
            raise TypeError("script source must be a string")
        if not source.strip() or "\0" in source:
            raise ValueError("script source must be nonempty and must not contain NUL")
        _executable(self.interpreter)
        object.__setattr__(self, "args", _arguments(self.args, "args"))
        object.__setattr__(
            self,
            "environment",
            _execution_environment(self.stdin, self.environment, self.cwd, self.timeout),
        )


@dataclass(frozen=True, slots=True)
class ShellExecutionRequest(_InlineExecutionRequest):
    """Inline shell source and settings for the sandbox's shell interpreter."""

    script: str
    interpreter: str = field(default="/bin/sh", kw_only=True)

    def __post_init__(self) -> None:
        self._validate(self.script)


@dataclass(frozen=True, slots=True)
class PythonExecutionRequest(_InlineExecutionRequest):
    """Inline Python source and settings for the sandbox's Python interpreter."""

    source: str
    interpreter: str = field(default="python3", kw_only=True)

    def __post_init__(self) -> None:
        self._validate(self.source)


@dataclass(frozen=True, slots=True)
class ExecutionRequest:
    """An argv command; strings are never interpreted by a host shell."""

    argv: tuple[str, ...]
    stdin: bytes | None = None
    environment: Mapping[str, str] = field(default_factory=dict)
    cwd: str = "/"
    timeout: float | None = None

    def __post_init__(self) -> None:
        argv = _arguments(self.argv, "argv")
        if not argv:
            raise ValueError("argv must contain an executable")
        _executable(argv[0])
        object.__setattr__(self, "argv", argv)
        object.__setattr__(
            self,
            "environment",
            _execution_environment(self.stdin, self.environment, self.cwd, self.timeout),
        )

    @classmethod
    def shell(cls, request: ShellExecutionRequest) -> ExecutionRequest:
        """Run ``script`` with a shell inside the sandbox, never on the host.

        The script is passed as one ``-c`` argument and each of ``args`` as a
        positional parameter (``$1``, ``$2``...), so arguments are never re-parsed
        by the shell; ``$0`` is ``isolattice-script``.

        Args:
            request: Validated shell source, positional parameters and execution settings.

        Returns:
            The request.

        Raises:
            TypeError: If ``request`` is not a shell request.
        """
        if not isinstance(request, ShellExecutionRequest):
            raise TypeError("request must be a ShellExecutionRequest")
        return cls(
            argv=(request.interpreter, "-c", request.script, "isolattice-script", *request.args),
            stdin=request.stdin,
            environment=request.environment,
            cwd=request.cwd,
            timeout=request.timeout,
        )

    @classmethod
    def python(cls, request: PythonExecutionRequest) -> ExecutionRequest:
        """Run Python ``source`` with an interpreter inside the sandbox.

        The interpreter runs in isolated mode (``-I``), so ``PYTHON*`` variables,
        the user site directory and the working directory are not added to the
        import path. ``sys.argv`` is ``["-c", *args]``.

        Args:
            request: Validated Python source, script arguments and execution settings.

        Returns:
            The request.

        Raises:
            TypeError: If ``request`` is not a Python request.
        """
        if not isinstance(request, PythonExecutionRequest):
            raise TypeError("request must be a PythonExecutionRequest")
        return cls(
            argv=(request.interpreter, "-I", "-c", request.source, *request.args),
            stdin=request.stdin,
            environment=request.environment,
            cwd=request.cwd,
            timeout=request.timeout,
        )


@dataclass(frozen=True, slots=True)
class EnvironmentInheritanceRequest:
    """An explicit allowlist and the variables selected from its source mapping."""

    names: tuple[str, ...]
    source: Mapping[str, str] = field(repr=False)
    required: bool = True

    def __post_init__(self) -> None:
        if not isinstance(self.source, Mapping):
            raise TypeError("source must be a mapping")
        if not isinstance(self.required, bool):
            raise TypeError("required must be a bool")
        names = _arguments(self.names, "names")
        if not names:
            raise ValueError("name at least one variable to inherit")
        if len(set(names)) != len(names):
            raise ValueError("inherited variable names must not repeat")
        inherited: dict[str, str] = {}
        for name in names:
            if _ENVIRONMENT_NAME.fullmatch(name) is None:
                raise ValueError("inherited variable names must use portable identifier syntax")
            if name not in self.source:
                if self.required:
                    raise ValueError(f"required variable {name} is not set")
                continue
            inherited[name] = self.source[name]
        object.__setattr__(self, "names", names)
        object.__setattr__(self, "source", _execution_environment(None, inherited, "/", None))


def inherit_environment(request: EnvironmentInheritanceRequest) -> dict[str, str]:
    """Copy only the explicitly named variables from ``source``.

    Isolattice never passes the host environment to a workload; use this to build an
    ``ExecutionRequest.environment`` from an explicit allowlist, for example
    ``inherit_environment(EnvironmentInheritanceRequest(("LANG", "TZ"), os.environ))``.

    Args:
        request: The validated allowlist and selected variables.

    Returns:
        A new dictionary holding the named variables that are present.

    Raises:
        TypeError: If ``request`` is not an ``EnvironmentInheritanceRequest``.
    """
    if not isinstance(request, EnvironmentInheritanceRequest):
        raise TypeError("request must be an EnvironmentInheritanceRequest")
    return dict(request.source)


@dataclass(frozen=True, slots=True)
class OutputChunk:
    """A bounded chunk of streamed workload output."""

    stream: Literal["stdout", "stderr"]
    data: bytes


@dataclass(frozen=True, slots=True)
class TerminationReport:
    """The verified outcome of terminating one containment boundary."""

    boundary_id: str
    attempts: int
    observations: int
    state: Literal["terminated", "non_empty", "unknown"]
    resources_released: bool
    notes: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class ResourceUsage:
    """A point-in-time resource reading of one running execution boundary.

    Fields a backend cannot read are ``None``; values are never estimated.
    """

    memory_bytes: int | None = None
    memory_peak_bytes: int | None = None
    cpu_seconds: float | None = None
    processes: int | None = None
    observed_at: float = field(default_factory=time.time)

    def __post_init__(self) -> None:
        for name in ("memory_bytes", "memory_peak_bytes", "processes"):
            value = getattr(self, name)
            if value is not None:
                _positive_integer(value, name, zero=True)
        if self.cpu_seconds is not None:
            _positive_number(self.cpu_seconds, "cpu_seconds", zero=True)
        _positive_number(self.observed_at, "observed_at", zero=True)


class ArtifactKind(StrEnum):
    """The kind of artifact recorded in a manifest."""

    WORKSPACE_SNAPSHOT = "workspace-snapshot"
    EXECUTION_CHECKPOINT = "execution-checkpoint"
    CONTAINER_SNAPSHOT = "container-snapshot"


@dataclass(frozen=True, slots=True)
class ArtifactSignature:
    """A detached signature over an artifact manifest's canonical payload."""

    algorithm: str
    key_id: str
    value: bytes

    def __post_init__(self) -> None:
        if (
            not isinstance(self.algorithm, str)
            or _SIGNATURE_ALGORITHM.fullmatch(self.algorithm) is None
        ):
            raise ValueError("signature algorithm must be a bounded identifier")
        if (
            not isinstance(self.key_id, str)
            or not self.key_id
            or len(self.key_id) > 256
            or not self.key_id.isprintable()
            or self.key_id != self.key_id.strip()
        ):
            raise ValueError("signature key_id must be a bounded printable identifier")
        if not isinstance(self.value, bytes):
            raise TypeError("signature value must be bytes")
        if not self.value:
            raise ValueError("signature value must be nonempty bytes")
        if len(self.value) > _MAX_SIGNATURE_BYTES:
            raise ValueError("signature value exceeds its size limit")


@dataclass(frozen=True, slots=True)
class ArtifactManifest:
    """Integrity and optional authenticity record for an artifact.

    The digest detects corruption. ``signature`` authenticates the canonical
    manifest payload when a trusted verifier is configured. ``archive`` is the
    artifact key the record was published under.
    """

    kind: ArtifactKind
    backend: str
    format: str
    archive: str
    sha256: str
    size: int
    created_at: str
    signature: ArtifactSignature | None = None
    metadata: Mapping[str, str] = field(default_factory=dict)
    """Backend state recorded at capture, such as engine and kernel versions.

    Covered by the signature. Restores compare it with the target environment.
    """

    def __post_init__(self) -> None:
        if not isinstance(self.kind, ArtifactKind):
            raise TypeError("kind must be an ArtifactKind")
        for name in ("backend", "format", "archive", "created_at"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value or "\0" in value:
                raise ValueError(f"{name} must be a nonempty string")
        validate_artifact_key(self.archive)
        if not isinstance(self.sha256, str) or re.fullmatch(r"[0-9a-f]{64}", self.sha256) is None:
            raise ValueError("sha256 must be 64 lowercase hexadecimal characters")
        _positive_integer(self.size, "size", zero=True)
        if self.signature is not None and not isinstance(self.signature, ArtifactSignature):
            raise TypeError("signature must be an ArtifactSignature or None")
        if not isinstance(self.metadata, Mapping):
            raise TypeError("metadata must be a mapping of strings")
        if len(self.metadata) > MAX_MANIFEST_METADATA:
            raise ValueError(f"metadata has more than {MAX_MANIFEST_METADATA} entries")
        for name, value in self.metadata.items():
            if not isinstance(name, str) or _METADATA_KEY.match(name) is None:
                raise ValueError(f"metadata key {name!r} is invalid")
            if not isinstance(value, str) or len(value) > _MAX_METADATA_VALUE or "\0" in value:
                raise ValueError(f"metadata value for {name!r} is invalid")
        object.__setattr__(self, "metadata", MappingProxyType(dict(sorted(self.metadata.items()))))

    def _record(self, *, include_signature: bool) -> dict[str, object]:
        record: dict[str, object] = {
            "kind": self.kind.value,
            "backend": self.backend,
            "format": self.format,
            "archive": self.archive,
            "sha256": self.sha256,
            "size": self.size,
            "created_at": self.created_at,
        }
        # Omitted when empty so manifests signed before metadata existed still verify.
        if self.metadata:
            record["metadata"] = dict(self.metadata)
        if include_signature and self.signature is not None:
            record["signature"] = {
                "algorithm": self.signature.algorithm,
                "key_id": self.signature.key_id,
                "value": base64.b64encode(self.signature.value).decode("ascii"),
            }
        return record

    def signing_payload(self) -> bytes:
        """Return canonical JSON for the manifest fields covered by its signature."""
        return json.dumps(
            self._record(include_signature=False),
            separators=(",", ":"),
            sort_keys=True,
        ).encode("utf-8")

    def to_json(self) -> bytes:
        """Encode the manifest as canonical UTF-8 JSON for an artifact store."""
        encoded = json.dumps(
            self._record(include_signature=True),
            indent=2,
            sort_keys=True,
        ).encode()
        if len(encoded) > MAX_MANIFEST_BYTES:
            raise ValueError("artifact manifest exceeds its size limit")
        return encoded

    @classmethod
    def from_json(cls, data: bytes) -> ArtifactManifest:
        """Decode a manifest produced by :meth:`to_json`.

        Args:
            data: The stored manifest bytes, at most ``MAX_MANIFEST_BYTES``.

        Returns:
            The validated manifest.

        Raises:
            ValueError: If the bytes are oversized, malformed or have unexpected fields.
        """
        if len(data) > MAX_MANIFEST_BYTES:
            raise ValueError("artifact manifest exceeds its size limit")
        try:
            record = json.loads(data)
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise ValueError("artifact manifest is not valid JSON") from error
        if not isinstance(record, dict) or set(record) - {"signature", "metadata"} != (
            _MANIFEST_FIELDS
        ):
            raise ValueError("artifact manifest has unexpected fields")
        metadata = record.get("metadata", {})
        if not isinstance(metadata, dict) or ("metadata" in record and not metadata):
            raise ValueError("artifact manifest metadata is malformed")
        try:
            raw_signature = record.get("signature")
            signature: ArtifactSignature | None = None
            if "signature" in record:
                if (
                    not isinstance(raw_signature, dict)
                    or set(raw_signature) != _SIGNATURE_FIELDS
                    or not isinstance(raw_signature["value"], str)
                ):
                    raise ValueError("artifact manifest signature is malformed")
                try:
                    signature = ArtifactSignature(
                        algorithm=raw_signature["algorithm"],
                        key_id=raw_signature["key_id"],
                        value=base64.b64decode(raw_signature["value"], validate=True),
                    )
                except (binascii.Error, TypeError, ValueError) as error:
                    raise ValueError("artifact manifest signature is malformed") from error
            return cls(
                kind=ArtifactKind(record["kind"]),
                backend=record["backend"],
                format=record["format"],
                archive=record["archive"],
                sha256=record["sha256"],
                size=record["size"],
                created_at=record["created_at"],
                signature=signature,
                metadata=metadata,
            )
        except (KeyError, TypeError) as error:
            raise ValueError(f"artifact manifest is malformed: {error}") from error


@dataclass(frozen=True, slots=True)
class ExecutionBatchRequest:
    """Executions for :meth:`SandboxPool.map`, in result order.

    Attributes:
        requests: The executions to run; normalized to a tuple. May be empty.

    Raises:
        TypeError: If ``requests`` is not an iterable of ``ExecutionRequest`` values.
    """

    requests: Iterable[ExecutionRequest]

    def __post_init__(self) -> None:
        if isinstance(self.requests, (str, bytes)) or not isinstance(self.requests, Iterable):
            raise TypeError("requests must be an iterable of ExecutionRequest objects")
        batch = tuple(self.requests)
        if not all(isinstance(request, ExecutionRequest) for request in batch):
            raise TypeError("requests must contain only ExecutionRequest objects")
        object.__setattr__(self, "requests", batch)


@dataclass(frozen=True, slots=True)
class ExecutionResult:
    """The completed execution: exit code, bounded output and cleanup report."""

    sandbox_id: str
    execution_id: str
    exit_code: int
    stdout: bytes
    stderr: bytes
    stdout_truncated: bool
    stderr_truncated: bool
    duration: float
    termination: TerminationReport
