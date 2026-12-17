"""Explicit Kubernetes Pod execution through ``kubectl`` with kernel-verified limits.

Each execution is one owned Pod, or one single-attempt Job with one Pod, in an
explicit namespace of an explicit kubeconfig context. The Pod is inspected after
admission, its kernel-visible isolation and cgroup limits are verified from
inside before the workload is exec'd, and termination uses UID-preconditioned
deletion confirmed by the API server reporting the Pod (and Job) gone.
"""

from __future__ import annotations

import asyncio
import json
import math
import re
import shutil
from collections.abc import Mapping
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from types import MappingProxyType
from typing import Literal, override

from .._async import raise_combined, settle
from ..backend import (
    Backend,
    BackendSession,
    Boundary,
    BoundaryCreationRequest,
    BoundaryStartRequest,
    BoundaryTerminationRequest,
    ExitCodeRequest,
    PreparationRequest,
    RecoverablePreparationRequest,
    RecoverableReconciliationRequest,
    RecoveryContext,
    RecoveryResource,
    _cleanup_failed_preparation,
    _recovery_backend,
)
from ..commands import CommandRequest, CommandRunner, SubprocessRunner
from ..errors import (
    SandboxBackendError,
    SandboxCapabilityError,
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
from . import _kubernetes_network as _network
from ._cli import (
    CommandError,
    json_object,
    mapping,
    raise_unknown_allocation,
    reap_client,
    reconcilable_id,
    run_command,
    string_list,
)

_PRODUCT = "Kubernetes"
_OWNER_LABEL = "io.isolattice.sandbox"
_EXECUTION_LABEL = "io.isolattice.execution"
_JOB_UID_LABEL = "batch.kubernetes.io/controller-uid"
_JOB_NAME_LABEL = "batch.kubernetes.io/job-name"
# The Job controller also sets these unprefixed identity labels on its Pods.
_UNPREFIXED_JOB_UID_LABEL = "controller-uid"
_UNPREFIXED_JOB_NAME_LABEL = "job-name"
_MIN_JOB_MINOR = 27
_CONTAINER = "workload"
_SCRATCH_VOLUME = "scratch"
_WORKSPACE = "/workspace"
_WORKSPACE_VOLUME = "workspace"
_USER = 65534
_PAGE = 4096
_ATTACH_ATTEMPTS = 5
_UID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\Z")
_DNS_LABEL = re.compile(r"[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?\Z")
_DNS_SUBDOMAIN = re.compile(r"[a-z0-9]([-a-z0-9]*[a-z0-9])?(\.[a-z0-9]([-a-z0-9]*[a-z0-9])?)*\Z")
_LABEL_NAME = re.compile(r"[A-Za-z0-9]([-A-Za-z0-9_.]{0,61}[A-Za-z0-9])?\Z")


def _label_key(key: object) -> bool:
    if not isinstance(key, str):
        return False
    prefix, _, name = key.rpartition("/")
    if prefix and (len(prefix) > 253 or _DNS_SUBDOMAIN.fullmatch(prefix) is None):
        return False
    return _LABEL_NAME.fullmatch(name) is not None


def _label_value(value: object) -> bool:
    return isinstance(value, str) and (value == "" or _LABEL_NAME.fullmatch(value) is not None)


_QUANTITY = re.compile(r"([0-9]+(?:\.[0-9]+)?)(m|k|M|G|T|P|E|Ki|Mi|Gi|Ti|Pi|Ei)?\Z")
_SCALE: dict[str | None, Decimal] = {
    None: Decimal(1),
    "m": Decimal("0.001"),
    **{suffix: Decimal(1000) ** power for power, suffix in enumerate("kMGTPE", 1)},
    **{f"{suffix}i": Decimal(1024) ** power for power, suffix in enumerate("KMGTPE", 1)},
}


def _quantity(value: object) -> Decimal | None:
    """Parse a canonical Kubernetes quantity; exponent forms are rejected."""
    if not isinstance(value, str):
        return None
    match = _QUANTITY.fullmatch(value)
    if match is None:
        return None
    number: str = match.group(1)
    suffix: str | None = match.group(2)
    try:
        return Decimal(number) * _SCALE[suffix]
    except InvalidOperation:
        return None


_DEFAULT_RUNNER = SubprocessRunner()


@dataclass(frozen=True, slots=True)
class _Cluster:
    executable: str
    kubeconfig: str
    context: str
    namespace: str
    image: str
    command_timeout: float
    startup_timeout: float
    server: str
    runner: CommandRunner = _DEFAULT_RUNNER
    service_account: str | None = None
    node_selector: tuple[tuple[str, str], ...] = ()
    jobs: bool = False
    namespace_uid: str | None = None

    def command(self, *args: str) -> tuple[str, ...]:
        return (
            self.executable,
            f"--kubeconfig={self.kubeconfig}",
            f"--context={self.context}",
            f"--namespace={self.namespace}",
            *args,
        )


async def _invoke(
    cluster: _Cluster,
    operation: str,
    *args: str,
    stdin: bytes | None = None,
    accepted: tuple[int, ...] = (0,),
) -> tuple[bytes, bytes, int]:
    result = await run_command(
        cluster.runner,
        cluster.command(*args),
        product=_PRODUCT,
        operation=operation,
        timeout=cluster.command_timeout,
        accepted=accepted,
        stdin=stdin,
    )
    return result.stdout, result.stderr, result.returncode


@dataclass(frozen=True, slots=True)
class _Limits:
    memory_bytes: int | None = None
    millicpu: int | None = None
    scratch_bytes: int | None = None

    @classmethod
    def from_policy(cls, policy: SandboxPolicy) -> _Limits:
        memory = policy.memory_bytes
        if memory is not None and not 6 * 1024 * 1024 <= memory < 2**63:
            raise SandboxCapabilityError("Kubernetes memory budget must be 6 MiB to 2^63-1")
        millicpu: int | None = None
        if policy.cpu_cores is not None:
            exact = Decimal(str(policy.cpu_cores)) * 1000
            if exact != exact.to_integral_value() or not 10 <= exact < 2**53:
                raise SandboxCapabilityError(
                    "Kubernetes CPU budget must be a whole number of millicores of at least 10m"
                )
            millicpu = int(exact)
        scratch = policy.scratch_bytes
        if policy.scratch_inodes is not None:
            raise SandboxCapabilityError(
                "Kubernetes emptyDir volumes cannot cap the number of inodes"
            )
        if scratch is not None and (scratch % _PAGE or scratch >= 2**63):
            raise SandboxCapabilityError(
                "Kubernetes scratch budget must be a multiple of 4096 bytes so the "
                "kernel-reported tmpfs size equals the request"
            )
        return cls(memory, millicpu, scratch)

    def resources(self) -> dict[str, str]:
        values: dict[str, str] = {}
        if self.memory_bytes is not None:
            values["memory"] = str(self.memory_bytes)
        if self.millicpu is not None:
            values["cpu"] = f"{self.millicpu}m"
        return values

    def checks(self, *, await_start: bool) -> _bootstrap.KernelChecks:
        return _bootstrap.KernelChecks(
            uid=_USER,
            gid=_USER,
            memory_bytes=self.memory_bytes,
            cpu_quota=self.millicpu * 100 if self.millicpu is not None else None,
            scratch_kib=self.scratch_bytes // 1024 if self.scratch_bytes is not None else None,
            await_start=await_start,
        )


def _report(
    available: bool,
    error: str | None = None,
    *,
    cluster: _Cluster | None = None,
    network_probe: bool = False,
    jobs: bool = False,
    workspace: bool = False,
) -> BackendReport:
    limited = CapabilityState.LIMITED if available else CapabilityState.UNSUPPORTED
    supported = CapabilityState.SUPPORTED if available else CapabilityState.UNSUPPORTED
    unsupported = CapabilityState.UNSUPPORTED
    if network_probe:
        isolation = CapabilityEvidence(
            limited,
            "an owned deny-all ingress/egress NetworkPolicy bound to the Pod UID; before "
            "exec an in-Pod probe must see the API service reachable, then denied once the "
            "policy exists; the CNI enforces it and cluster-scoped policies are trusted",
        )
        allowlist = CapabilityEvidence(
            supported,
            "owned NetworkPolicy egress ipBlock rules and deny-all ingress, gated per Pod on "
            "observed enforcement of the same policy; the CNI plug-in is trusted",
        )
    else:
        isolation = CapabilityEvidence(
            unsupported,
            "Pods always join the cluster network; configure network_probe_image to "
            "enforce and verify an owned NetworkPolicy",
        )
        allowlist = CapabilityEvidence(
            unsupported, "configure network_probe_image to enforce egress allowlists"
        )
    capabilities = {
        Capability.FILESYSTEM_ISOLATION: CapabilityEvidence(
            limited,
            "read-only image root without host paths; the kubelet adds a writable "
            "/dev/termination-log file on the node disk, /dev/shm and read-only /etc/hosts",
        ),
        Capability.NETWORK_ISOLATION: isolation,
        Capability.NETWORK_ALLOWLIST: allowlist,
        Capability.PROCESS_ISOLATION: CapabilityEvidence(
            limited,
            "private PID namespace; zero capabilities, no-new-privileges, seccomp filter mode "
            "and the unprivileged UID are read from /proc/self/status before exec",
        ),
        Capability.VERIFIED_TERMINATION: CapabilityEvidence(
            limited,
            "UID-preconditioned foreground Job deletion and Pod deletion, confirmed when "
            "the API server reports neither the Job nor any Pod it controls; the API "
            "server, Job controller, kubelet and container runtime are trusted"
            if jobs
            else "UID-preconditioned Pod deletion, confirmed when the API server no longer "
            "reports the Pod; the API server, kubelet and container runtime are trusted",
        ),
        Capability.ENVIRONMENT_ISOLATION: CapabilityEvidence(
            limited,
            "the image environment, HOSTNAME and the KUBERNETES_SERVICE_* variables are "
            "always present; service links and service-account tokens are disabled",
        ),
        Capability.RESOURCE_LIMITS: CapabilityEvidence(
            limited,
            "per-container cgroup v2 memory and CPU limits verified from inside the workload",
        ),
        Capability.MEMORY_LIMIT: CapabilityEvidence(
            supported,
            "container memory.max with swap disabled, read from the workload cgroup before "
            "exec, failing closed",
        ),
        Capability.CPU_LIMIT: CapabilityEvidence(
            supported,
            "container cpu.max quota over 100 ms periods, read from the workload cgroup "
            "before exec, failing closed",
        ),
        Capability.PROCESS_LIMIT: CapabilityEvidence(
            unsupported, "Kubernetes only offers a node-wide per-Pod PID limit"
        ),
        Capability.SNAPSHOTS: CapabilityEvidence(unsupported, "not implemented for Kubernetes"),
        Capability.CHECKPOINTS: CapabilityEvidence(unsupported, "not implemented for Kubernetes"),
        Capability.INSTANCE_LIMITS: CapabilityEvidence(
            unsupported, "Pods of one sandbox do not share an aggregate cgroup"
        ),
        Capability.DISK_LIMIT: CapabilityEvidence(
            limited,
            "memory-backed emptyDir at /tmp whose tmpfs size is read from /proc/self/mounts; "
            "the kubelet's /dev/termination-log file is writable and not size-capped",
        ),
        Capability.WORKSPACE: CapabilityEvidence(
            supported,
            f"an owned ReadWriteOnce PersistentVolumeClaim per instance, checked after "
            f"admission and mounted at {_WORKSPACE} in every Pod, whose admitted volume and "
            "mount are verified; it is deleted with a UID precondition and confirmed absent "
            "on close. The StorageClass and CSI driver are trusted for capacity, durability "
            "and reclaiming the bound volume",
        )
        if workspace
        else CapabilityEvidence(
            unsupported, "configure workspace_bytes to give each instance an owned claim"
        ),
        Capability.PAUSE: CapabilityEvidence(unsupported, "Kubernetes has no Pod pause operation"),
        Capability.BIND_MOUNTS: CapabilityEvidence(
            unsupported, "host paths are refused; node files are not caller files"
        ),
        Capability.RESOURCE_MONITORING: CapabilityEvidence(
            unsupported, "the metrics API is optional and not read by this backend"
        ),
    }
    return BackendReport(
        name="kubernetes",
        available=available,
        capabilities=capabilities,
        limitations=(
            "Pods share the node kernel; kernel, runtime or cluster exploits are out of scope.",
            "Network restriction needs network_probe_image and a CNI plug-in that enforces "
            "NetworkPolicy; cluster-scoped and CNI-specific policies are trusted."
            if network_probe
            else "Networking is always enabled; policies must request network=ENABLED.",
            (
                "Each execution is a separate single-attempt Job with one Pod; "
                if jobs
                else "Each execution is a separate Pod; "
            )
            + (
                "only the owned workspace claim persists between executions; ReadWriteOnce "
                "keeps an instance's Pods on the node that mounts it."
                if workspace
                else "nothing persists between executions."
            ),
            "The cluster control plane, node, image and admission chain are trusted.",
            "The image must already be on the node and provide a POSIX /bin/sh.",
            "Workload output is also kept in node container logs until the Pod is deleted.",
            "Environment values and command arguments are visible to namespace readers.",
            "Pods run as the configured ServiceAccount (or the namespace default) and its "
            "API token is never mounted; node selectors constrain only the scheduler.",
            # Kept last: examples print it as the cluster identity.
            f"Kubernetes API {cluster.server}; namespace {cluster.namespace}."
            if cluster is not None
            else "Cluster identity has not been established.",
        ),
        error=error,
    )


def _claim_name(sandbox_id: str) -> str:
    return f"isolattice-{sandbox_id}-workspace"


def _status_error(stderr: bytes) -> str | None:
    text = stderr.decode("utf-8", "replace")
    for reason in ("NotFound", "Conflict"):
        if f"({reason})" in text:
            return reason
    return None


@dataclass(frozen=True, slots=True)
class KubernetesBackendConfiguration:
    """Settings for one explicit Kubernetes namespace.

    ``kubeconfig``, ``context`` and ``namespace`` are always passed to
    ``kubectl`` so ambient configuration is never consulted. ``image`` must be
    present on the node because Pods are created with ``imagePullPolicy: Never``.

    ``network_probe_image`` enables ``network=NONE`` and ``network=ALLOWLIST``.
    It must be on the node and provide ``/bin/sh`` and ``nc`` (for example
    BusyBox). The namespace must be dedicated to Isolattice: any NetworkPolicy
    not owned by the execution that selects its Pod is rejected, because
    NetworkPolicy allow rules are additive.

    ``service_account`` names an existing ServiceAccount in the namespace that
    each Pod runs as, so namespace admission, image-pull secrets and policy
    bound to it apply. Its API token is never mounted, so RBAC bound to it
    grants the workload no API access. ``node_selector`` pins Pods to nodes
    whose labels match every entry; admission may add constraints but must
    keep each configured entry.

    ``workload="job"`` wraps each Pod in a ``batch/v1`` Job with
    ``backoffLimit: 0``, one completion and parallelism one, so cluster policy,
    quota and auditing that apply to Jobs also apply to sandboxes. The Job's UID
    is the containment identity: termination deletes the Job in the foreground
    and its Pod, and succeeds only when neither is reported. It needs Kubernetes
    1.27 or newer.

    ``workspace_bytes`` enables ``workspace=True``: each instance gets an owned
    ``ReadWriteOnce`` PersistentVolumeClaim of that size, of
    ``workspace_storage_class`` or the namespace default, mounted at
    ``/workspace`` in every Pod. Pods also get ``fsGroup`` 65534 so drivers
    that honour it make the volume writable. Closing the instance deletes the
    claim with a UID precondition and waits until the API server no longer
    reports it. The StorageClass decides whether the size is enforced and
    whether the bound volume is deleted (use ``reclaimPolicy: Delete``).

    ``node_selector`` is frozen into a read-only mapping when the configuration
    is built, and ``runner`` replaces the subprocess runner that starts ``kubectl``.
    """

    kubeconfig: str
    context: str
    namespace: str
    image: str
    executable: str | None = None
    command_timeout: float = 15.0
    startup_timeout: float = 60.0
    network_probe_image: str | None = None
    service_account: str | None = None
    node_selector: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))
    runner: CommandRunner | None = None
    workload: Literal["pod", "job"] = "pod"
    workspace_bytes: int | None = None
    workspace_storage_class: str | None = None

    def __post_init__(self) -> None:
        if self.workload not in ("pod", "job"):
            raise ValueError("workload must be 'pod' or 'job'")
        workspace_bytes = self.workspace_bytes
        if workspace_bytes is not None and (
            type(workspace_bytes) is not int or not 0 < workspace_bytes < 2**63
        ):
            raise ValueError("workspace_bytes must be a positive integer below 2^63")
        storage_class = self.workspace_storage_class
        if storage_class is not None and (
            workspace_bytes is None
            or not isinstance(storage_class, str)
            or len(storage_class) > 253
            or _DNS_SUBDOMAIN.fullmatch(storage_class) is None
        ):
            raise ValueError(
                "workspace_storage_class must be a DNS-1123 subdomain and needs workspace_bytes"
            )
        if self.network_probe_image is not None and (
            not isinstance(self.network_probe_image, str) or not self.network_probe_image
        ):
            raise ValueError("network_probe_image must be a nonempty image reference")
        for name, value in (
            ("kubeconfig", self.kubeconfig),
            ("context", self.context),
            ("namespace", self.namespace),
            ("image", self.image),
            *(
                (("network_probe_image", self.network_probe_image),)
                if self.network_probe_image
                else ()
            ),
        ):
            if not isinstance(value, str) or not value or value.startswith("-") or "\0" in value:
                raise ValueError(f"{name} must be a nonempty explicit value")
        if _DNS_LABEL.fullmatch(self.namespace) is None:
            raise ValueError("namespace must be a DNS-1123 label")
        if self.executable is not None and (
            not isinstance(self.executable, str) or not self.executable
        ):
            raise ValueError("executable must be a nonempty path or command")
        _positive_number(self.command_timeout, "command_timeout")
        _positive_number(self.startup_timeout, "startup_timeout")
        if self.service_account is not None and (
            not isinstance(self.service_account, str)
            or len(self.service_account) > 253
            or _DNS_SUBDOMAIN.fullmatch(self.service_account) is None
        ):
            raise ValueError("service_account must be a DNS-1123 subdomain")
        if not isinstance(self.node_selector, Mapping):
            raise TypeError("node_selector must be a mapping of label keys to values")
        selector = dict(sorted(dict(self.node_selector).items()))
        for key, value in selector.items():
            if not _label_key(key) or not _label_value(value):
                raise ValueError("node_selector entries must be valid Kubernetes labels")
        object.__setattr__(self, "node_selector", MappingProxyType(selector))
        if self.runner is not None and not isinstance(self.runner, CommandRunner):
            raise TypeError("runner must be a CommandRunner")


class KubernetesBackend(Backend):
    """Run each execution as an owned Pod in one explicit namespace."""

    def __init__(self, configuration: KubernetesBackendConfiguration, /) -> None:
        if not isinstance(configuration, KubernetesBackendConfiguration):
            raise TypeError("configuration must be a KubernetesBackendConfiguration")
        self._workspace_bytes = configuration.workspace_bytes
        self._workspace_storage_class = configuration.workspace_storage_class
        self._jobs = configuration.workload == "job"
        self._service_account = configuration.service_account
        self._node_selector = tuple(configuration.node_selector.items())
        self._network_probe_image = configuration.network_probe_image
        self._kubeconfig = configuration.kubeconfig
        self._context = configuration.context
        self._namespace = configuration.namespace
        self._image = configuration.image
        self._executable = configuration.executable
        self._command_timeout = configuration.command_timeout
        self._startup_timeout = configuration.startup_timeout
        self._runner = configuration.runner or _DEFAULT_RUNNER

    async def _probe(self) -> _Cluster:
        executable = self._executable or shutil.which("kubectl")
        if executable is None:
            raise SandboxBackendError("kubectl executable was not found")
        cluster = _Cluster(
            executable,
            self._kubeconfig,
            self._context,
            self._namespace,
            self._image,
            self._command_timeout,
            self._startup_timeout,
            "",
            self._runner,
        )
        stdout, _, _ = await _invoke(cluster, "server discovery", "version", "--output=json")
        version = mapping(
            json_object(stdout, _PRODUCT, "server discovery").get("serverVersion"),
            _PRODUCT,
            "server version",
        )
        git_version = version.get("gitVersion")
        if not isinstance(git_version, str):
            raise SandboxBackendError("Kubernetes did not report its server version")
        if self._jobs:
            minor = re.match(r"v1\.([0-9]+)\.", git_version)
            if minor is None or int(minor.group(1)) < _MIN_JOB_MINOR:
                raise SandboxBackendError(
                    "Kubernetes Jobs need API server 1.27 or newer, which labels Job "
                    "Pods with batch.kubernetes.io/controller-uid"
                )
        stdout, _, _ = await _invoke(
            cluster, "namespace discovery", "get", "namespace", self._namespace, "--output=json"
        )
        namespace = json_object(stdout, _PRODUCT, "namespace discovery")
        metadata = mapping(namespace.get("metadata"), _PRODUCT, "namespace metadata")
        status = mapping(namespace.get("status"), _PRODUCT, "namespace status")
        if metadata.get("name") != self._namespace or status.get("phase") != "Active":
            raise SandboxBackendError("the configured Kubernetes namespace is not active")
        namespace_uid = metadata.get("uid")
        if not isinstance(namespace_uid, str) or _UID.fullmatch(namespace_uid) is None:
            namespace_uid = None
        if self._service_account is not None:
            stdout, _, _ = await _invoke(
                cluster,
                "ServiceAccount discovery",
                "get",
                "serviceaccount",
                self._service_account,
                "--output=json",
            )
            account = mapping(
                json_object(stdout, _PRODUCT, "ServiceAccount discovery").get("metadata"),
                _PRODUCT,
                "ServiceAccount metadata",
            )
            if account.get("name") != self._service_account:
                raise SandboxBackendError("the configured ServiceAccount was not found")
        return _Cluster(
            executable,
            self._kubeconfig,
            self._context,
            self._namespace,
            self._image,
            self._command_timeout,
            self._startup_timeout,
            git_version,
            self._runner,
            self._service_account,
            self._node_selector,
            self._jobs,
            namespace_uid,
        )

    @override
    async def discover(self) -> BackendReport:
        probe = self._network_probe_image is not None
        workspace = self._workspace_bytes is not None
        try:
            cluster = await self._probe()
        except (SandboxBackendError, SandboxCapabilityError) as error:
            return _report(
                False, str(error), network_probe=probe, jobs=self._jobs, workspace=workspace
            )
        return _report(
            True, cluster=cluster, network_probe=probe, jobs=self._jobs, workspace=workspace
        )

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
        network: _network.NetworkPlan | None = None
        if policy.network is not NetworkAccess.ENABLED:
            if self._network_probe_image is None:
                raise SandboxCapabilityError(
                    "Kubernetes Pods always join the cluster network; configure "
                    "network_probe_image to enforce and verify an owned NetworkPolicy, or "
                    "set network=NetworkAccess.ENABLED to accept that explicitly"
                )
            network = _network.NetworkPlan(
                policy.network,
                policy.egress_allowlist,
                self._network_probe_image,
                max(1, math.ceil(self._startup_timeout / 3)),
            )
        if not policy.read_only_root:
            raise SandboxCapabilityError("a writable container root is not implemented")
        if policy.workspace:
            if policy.workspace_bytes is not None:
                raise SandboxCapabilityError(
                    "Kubernetes cannot guarantee a policy workspace_bytes cap: the StorageClass "
                    "decides whether a claim size is enforced; size the claim with the "
                    "backend's workspace_bytes instead"
                )
            if self._workspace_bytes is None:
                raise SandboxCapabilityError(
                    "Kubernetes workspaces need workspace_bytes, which gives each instance "
                    "an owned PersistentVolumeClaim"
                )
            if Capability.DISK_LIMIT in policy.required_capabilities:
                raise SandboxCapabilityError(
                    "DISK_LIMIT cannot be required with a workspace: the StorageClass, not "
                    "Isolattice, decides whether the claim size is enforced"
                )
        if policy.instance_budget is not None:
            raise SandboxCapabilityError("Kubernetes instance budgets are not implemented")
        if policy.process_limit is not None:
            raise SandboxCapabilityError(
                "Kubernetes has no per-Pod process limit; only a node-wide PID limit exists"
            )
        limits = _Limits.from_policy(policy)
        budgets = {
            Capability.MEMORY_LIMIT: limits.memory_bytes,
            Capability.CPU_LIMIT: limits.millicpu,
        }
        for capability in policy.required_capabilities:
            if capability in budgets and budgets[capability] is None:
                raise SandboxCapabilityError(
                    f"required capability {capability.value} needs an explicit budget"
                )
        cluster = await self._probe()
        report = _report(
            True,
            cluster=cluster,
            network_probe=network is not None,
            jobs=self._jobs,
            workspace=policy.workspace,
        )
        for capability in policy.required_capabilities:
            evidence = report.capabilities[capability]
            if evidence.state is not CapabilityState.SUPPORTED:
                raise SandboxCapabilityError(
                    f"required capability {capability.value} is {evidence.state.value}: "
                    f"{evidence.detail}"
                )
        grace = max(1, math.ceil(policy.termination.graceful_timeout))
        if recovery is not None:
            if cluster.namespace_uid is None:
                raise SandboxBackendError("Kubernetes did not return the original namespace UID")
            await recovery.record_resource(
                RecoveryResource("namespace", cluster.namespace, cluster.namespace_uid)
            )
        session = _KubernetesSession(cluster, limits, grace, network, recovery)
        if policy.workspace:
            assert self._workspace_bytes is not None
            owner = reconcilable_id(sandbox_id)
            try:
                await session._allocate_workspace(
                    owner, self._workspace_bytes, self._workspace_storage_class
                )
            except BaseException as error:
                await _cleanup_failed_preparation(
                    session, error, "Kubernetes workspace allocation and cleanup failed"
                )
        return session

    @override
    async def reconcile_recoverable(
        self, reconciliation: RecoverableReconciliationRequest, /
    ) -> tuple[TerminationReport, ...]:
        sandbox_id = reconciliation.sandbox_id
        policy = reconciliation.policy
        recovery = reconciliation.recovery
        sandbox_id = reconcilable_id(sandbox_id)
        if recovery is None or recovery.backend != _recovery_backend(self):
            raise TerminationVerificationError("Kubernetes recovery evidence is incomplete")
        if not recovery.ready:
            if recovery.boundaries:
                raise TerminationVerificationError("Kubernetes recovery evidence is inconsistent")
            if all(resource.kind == "namespace" for resource in recovery.resources):
                # Every allocation is preceded by a journaled intent, so none was requested.
                return ()
        cluster = await self._probe()
        namespaces = [resource for resource in recovery.resources if resource.kind == "namespace"]
        if (
            len(namespaces) != 1
            or namespaces[0].name != cluster.namespace
            or namespaces[0].identifier is None
            or namespaces[0].identifier != cluster.namespace_uid
            or namespaces[0].owner_id is not None
        ):
            raise TerminationVerificationError("Kubernetes namespace identity does not match")
        grace = max(1, math.ceil(policy.graceful_timeout))
        session = _KubernetesSession(cluster, _Limits(), grace)
        session._strict_recovery = True
        boundaries: dict[str, Boundary] = {}
        expected_kind = "job" if cluster.jobs else "pod"
        for item in recovery.boundaries:
            if (
                item.kind != expected_kind
                or item.name != f"isolattice-{item.execution_id}"
                or not isinstance(item.identifier, str)
                or _UID.fullmatch(item.identifier) is None
                or item.identifier in boundaries
            ):
                raise TerminationVerificationError("Kubernetes boundary identity is incomplete")
            reconcilable_id(item.execution_id)
            boundaries[item.identifier] = Boundary(
                item.identifier, item.name, sandbox_id, item.execution_id, start_requested=True
            )
        claim: RecoveryResource | None = None
        claim_intent = False
        network_intents: dict[str, str] = {}
        for resource in recovery.resources:
            if resource.kind == "namespace":
                continue
            if resource.kind == "pvc-intent":
                if (
                    claim_intent
                    or resource.name != _claim_name(sandbox_id)
                    or resource.identifier is not None
                    or resource.owner_id is not None
                ):
                    raise TerminationVerificationError("Kubernetes workspace intent is invalid")
                claim_intent = True
                continue
            if resource.kind == "networkpolicy-intent":
                boundary = boundaries.get(resource.owner_id or "")
                if (
                    resource.identifier is not None
                    or boundary is None
                    or resource.name != boundary.name
                    or boundary.boundary_id in network_intents
                ):
                    raise TerminationVerificationError("Kubernetes network intent is invalid")
                network_intents[boundary.boundary_id] = resource.name
                continue
            uid = resource.identifier
            if not isinstance(uid, str) or _UID.fullmatch(uid) is None:
                raise TerminationVerificationError("Kubernetes resource identity is incomplete")
            if resource.kind == "pvc":
                if (
                    claim is not None
                    or resource.name != _claim_name(sandbox_id)
                    or resource.owner_id is not None
                ):
                    raise TerminationVerificationError("Kubernetes workspace identity is invalid")
                claim = resource
            elif resource.kind == "networkpolicy":
                boundary = boundaries.get(resource.owner_id or "")
                if (
                    boundary is None
                    or resource.name != boundary.name
                    or boundary.boundary_id in session._network_uids
                ):
                    raise TerminationVerificationError("Kubernetes network identity is invalid")
                session._network_uids[boundary.boundary_id] = uid
            elif resource.kind == "job-pod":
                boundary = boundaries.get(resource.owner_id or "")
                if (
                    not cluster.jobs
                    or boundary is None
                    or _DNS_LABEL.fullmatch(resource.name) is None
                    or boundary.boundary_id in session._pods
                ):
                    raise TerminationVerificationError("Kubernetes Job Pod identity is invalid")
                session._pods[boundary.boundary_id] = (resource.name, uid)
            else:
                raise TerminationVerificationError("Kubernetes resource type is not recognized")
        if cluster.jobs and set(session._pods) != set(boundaries):
            raise TerminationVerificationError("Kubernetes Job Pod identity is incomplete")
        if set(network_intents) != set(session._network_uids):
            raise TerminationVerificationError("Kubernetes NetworkPolicy identity is incomplete")
        if claim_intent and claim is None:
            raise TerminationVerificationError(
                "Kubernetes workspace allocation remains uncertain without its original UID"
            )

        # Inspect every recorded object before deleting anything. Name-only or
        # owner-labelled objects without an original UID never become evidence.
        for kind in ("Job", "Pod") if cluster.jobs else ("Pod",):
            stdout, _, _ = await _invoke(
                cluster,
                f"owned {kind} recovery listing",
                "get",
                "jobs" if kind == "Job" else "pods",
                f"--selector={_OWNER_LABEL}={sandbox_id}",
                "--output=json",
            )
            items = json_object(stdout, _PRODUCT, f"owned {kind} recovery listing").get("items")
            if not isinstance(items, list):
                raise SandboxBackendError(f"Kubernetes returned an invalid {kind} list")
            expected = (
                set(boundaries)
                if kind == "Job" or not cluster.jobs
                else {uid for _, uid in session._pods.values()}
            )
            for item in items:
                metadata = mapping(
                    mapping(item, _PRODUCT, kind).get("metadata"), _PRODUCT, f"{kind} metadata"
                )
                uid = metadata.get("uid")
                if not isinstance(uid, str) or uid not in expected:
                    raise TerminationVerificationError(
                        f"Kubernetes found an unrecorded owned {kind}"
                    )

        for kind, plural, expected in (
            (
                "PersistentVolumeClaim",
                "persistentvolumeclaims",
                {claim.identifier} if claim else set(),
            ),
            ("NetworkPolicy", "networkpolicies", set(session._network_uids.values())),
        ):
            stdout, _, _ = await _invoke(
                cluster,
                f"owned {kind} recovery listing",
                "get",
                plural,
                f"--selector={_OWNER_LABEL}={sandbox_id}",
                "--output=json",
            )
            items = json_object(stdout, _PRODUCT, f"owned {kind} recovery listing").get("items")
            if not isinstance(items, list):
                raise SandboxBackendError(f"Kubernetes returned an invalid {kind} list")
            for item in items:
                metadata = mapping(
                    mapping(item, _PRODUCT, kind).get("metadata"), _PRODUCT, f"{kind} metadata"
                )
                uid = metadata.get("uid")
                if not isinstance(uid, str) or uid not in expected:
                    raise TerminationVerificationError(
                        f"Kubernetes found an unrecorded owned {kind}"
                    )

        for boundary in boundaries.values():
            if cluster.jobs:
                await session._inspect_job(boundary)
                child = await session._inspect(boundary)
                children = await session._job_pods(boundary)
                if child is not None and not children:
                    raise TerminationVerificationError("Kubernetes Job Pod ownership changed")
            else:
                await session._inspect(boundary)
            session._network_requested.add(boundary.boundary_id)
            await session._inspect_network(boundary)
        session._claim = _claim_name(sandbox_id)
        session._claim_owner = sandbox_id
        session._claim_uid = claim.identifier if claim is not None else None
        await session._inspect_claim(session._claim, sandbox_id)

        reports: list[TerminationReport] = []
        for boundary in boundaries.values():
            report = await session.terminate(
                BoundaryTerminationRequest(boundary, policy, asyncio.Event())
            )
            reports.append(_require_terminated(report, boundary.boundary_id))
        if claim is not None:
            await session.close()
        return tuple(reports)


class _KubernetesSession(BackendSession):
    backend_name = "kubernetes"

    def __init__(
        self,
        cluster: _Cluster,
        limits: _Limits,
        grace_seconds: int,
        network: _network.NetworkPlan | None = None,
        recovery: RecoveryContext | None = None,
    ) -> None:
        self._cluster = cluster
        self._limits = limits
        self._grace_seconds = grace_seconds
        self._network = network
        self._recovery = recovery
        self._network_requested: set[str] = set()
        self._network_uids: dict[str, str] = {}
        self._network_pending: set[str] = set()
        self._strict_recovery = False
        # Job mode: the controller-created Pod (name, UID) and labels of each Job UID.
        self._pods: dict[str, tuple[str, str]] = {}
        self._labels: dict[str, dict[str, str]] = {}
        # Workspace claim: name and owner once creation was attempted, UID once verified.
        self._claim: str | None = None
        self._claim_owner: str | None = None
        self._claim_uid: str | None = None
        self._claim_pending = False
        self._claim_ready = False
        self._closed = False

    @override
    def recovery_boundary_kind(self) -> str:
        return "job" if self._cluster.jobs else "pod"

    @property
    @override
    def workspace_path(self) -> str | None:
        return _WORKSPACE if self._claim_ready else None

    async def _allocate_workspace(
        self, sandbox_id: str, size: int, storage_class: str | None
    ) -> None:
        name = _claim_name(sandbox_id)
        spec: dict[str, object] = {
            "accessModes": ["ReadWriteOnce"],
            "volumeMode": "Filesystem",
            "resources": {"requests": {"storage": str(size)}},
        }
        if storage_class is not None:
            spec["storageClassName"] = storage_class
        if self._recovery is not None:
            await self._recovery.record_resource(RecoveryResource("pvc-intent", name))
        manifest = {
            "apiVersion": "v1",
            "kind": "PersistentVolumeClaim",
            "metadata": {
                "name": name,
                "namespace": self._cluster.namespace,
                "labels": {_OWNER_LABEL: sandbox_id},
            },
            "spec": spec,
        }
        self._claim = name
        self._claim_owner = sandbox_id
        self._claim_pending = True
        try:
            stdout, _, _ = await _invoke(
                self._cluster,
                "PersistentVolumeClaim creation",
                "create",
                "--filename=-",
                "--output=json",
                stdin=json.dumps(manifest).encode(),
            )
            claim = json_object(stdout, _PRODUCT, "PersistentVolumeClaim creation")
            metadata = mapping(claim.get("metadata"), _PRODUCT, "PersistentVolumeClaim metadata")
            uid = metadata.get("uid")
            if not isinstance(uid, str) or _UID.fullmatch(uid) is None:
                raise SandboxBackendError("Kubernetes did not return a PersistentVolumeClaim UID")
        except BaseException as error:
            if isinstance(error, CommandError) and not error.possibly_accepted:
                self._claim = self._claim_owner = None
                self._claim_pending = False
            raise_unknown_allocation(_PRODUCT, f"PersistentVolumeClaim {name}", error)
        self._claim_uid = uid
        self._claim_pending = False
        if self._recovery is not None:
            await self._recovery.record_resource(RecoveryResource("pvc", name, uid))
        labels = mapping(metadata.get("labels"), _PRODUCT, "PersistentVolumeClaim labels")
        applied = mapping(claim.get("spec"), _PRODUCT, "PersistentVolumeClaim spec")
        resources = mapping(applied.get("resources"), _PRODUCT, "claim resources")
        requests = mapping(resources.get("requests"), _PRODUCT, "claim requests")
        if (
            metadata.get("name") != name
            or metadata.get("namespace") != self._cluster.namespace
            or labels.get(_OWNER_LABEL) != sandbox_id
            or applied.get("accessModes") != ["ReadWriteOnce"]
            or applied.get("volumeMode") != "Filesystem"
            or _quantity(requests.get("storage")) != size
            or (storage_class is not None and applied.get("storageClassName") != storage_class)
            or any(
                applied.get(key) is not None
                for key in ("dataSource", "dataSourceRef", "selector", "volumeName")
            )
        ):
            raise SandboxCapabilityError(
                "Kubernetes did not admit the requested owned workspace claim"
            )
        self._claim_ready = True

    @override
    async def close(self) -> None:
        if self._closed:
            return
        self._claim_ready = False
        if self._claim_pending:
            raise TerminationVerificationError(
                "Kubernetes workspace allocation remains uncertain without its original UID"
            )
        if self._claim is None or self._claim_owner is None:
            self._closed = True
            return
        try:
            await self._release_claim(self._claim, self._claim_owner)
        except (SandboxBackendError, TimeoutError) as error:
            raise TerminationVerificationError(
                f"Kubernetes workspace claim {self._claim} could not be verified as deleted"
            ) from error
        self._closed = True

    async def _release_claim(self, name: str, owner: str) -> None:
        """Delete the owned claim by UID; protection keeps it while any Pod mounts it."""
        path = f"/api/v1/namespaces/{self._cluster.namespace}/persistentvolumeclaims/{name}"
        async with asyncio.timeout(self._cluster.startup_timeout):
            while True:
                uid = await self._inspect_claim(name, owner)
                if uid is None:
                    return
                options = {
                    "apiVersion": "v1",
                    "kind": "DeleteOptions",
                    "preconditions": {"uid": uid},
                }
                _, stderr, returncode = await _invoke(
                    self._cluster,
                    "PersistentVolumeClaim deletion",
                    "delete",
                    f"--raw={path}",
                    "--filename=-",
                    stdin=json.dumps(options).encode(),
                    accepted=(0, 1),
                )
                if returncode != 0 and _status_error(stderr) is None:
                    raise SandboxBackendError(
                        "Kubernetes rejected the UID-preconditioned claim deletion"
                    )
                await asyncio.sleep(0.25)

    async def _inspect_claim(self, name: str, owner: str) -> str | None:
        stdout, _, _ = await _invoke(
            self._cluster,
            "PersistentVolumeClaim reconciliation",
            "get",
            "persistentvolumeclaim",
            name,
            "--ignore-not-found",
            "--output=json",
        )
        if not stdout.strip():
            return None
        claim = json_object(stdout, _PRODUCT, "PersistentVolumeClaim reconciliation")
        metadata = mapping(claim.get("metadata"), _PRODUCT, "PersistentVolumeClaim metadata")
        uid = metadata.get("uid")
        if not isinstance(uid, str) or _UID.fullmatch(uid) is None:
            raise SandboxBackendError("Kubernetes returned a PersistentVolumeClaim without a UID")
        if self._claim_uid is None:
            raise SandboxBackendError(
                "refusing to delete a PersistentVolumeClaim without its original UID"
            )
        if uid != self._claim_uid:
            raise SandboxBackendError(
                "refusing to delete a PersistentVolumeClaim with a different UID"
            )
        labels = mapping(metadata.get("labels"), _PRODUCT, "claim labels")
        if labels.get(_OWNER_LABEL) != owner or (
            self._strict_recovery
            and (
                metadata.get("name") != name or metadata.get("namespace") != self._cluster.namespace
            )
        ):
            raise SandboxBackendError(
                "refusing to delete a PersistentVolumeClaim without its owner label"
            )
        return uid

    def _pod_ref(self, boundary: Boundary) -> tuple[str, str] | None:
        """Return the Pod name and UID of ``boundary``, once known."""
        if not self._cluster.jobs:
            return boundary.name, boundary.boundary_id
        return self._pods.get(boundary.boundary_id)

    def _pod_name(self, boundary: Boundary) -> str:
        reference = self._pod_ref(boundary)
        if reference is None:
            raise SandboxBackendError("the Kubernetes Job has no verified Pod")
        return reference[0]

    def _workspace_volume(self) -> dict[str, object]:
        return {"name": _WORKSPACE_VOLUME, "persistentVolumeClaim": {"claimName": self._claim}}

    def _deadline(self, request: ExecutionRequest) -> int | None:
        if request.timeout is None:
            return None
        # A server-side backstop if this client disappears; the runtime enforces the timeout.
        return math.ceil(request.timeout + self._cluster.startup_timeout + self._grace_seconds)

    def _manifest(
        self, request: ExecutionRequest, name: str, sandbox_id: str, execution_id: str
    ) -> dict[str, object]:
        resources = self._limits.resources()
        container: dict[str, object] = {
            "name": _CONTAINER,
            "image": self._cluster.image,
            "imagePullPolicy": "Never",
            "command": list(
                _bootstrap.command(
                    self._limits.checks(await_start=True), request.argv, execution_id
                )
            ),
            "workingDir": request.cwd,
            "env": [{"name": key, "value": value} for key, value in request.environment.items()],
            "stdin": True,
            "stdinOnce": True,
            "tty": False,
            "resources": {"limits": resources, "requests": resources},
            "securityContext": {
                "allowPrivilegeEscalation": False,
                "privileged": False,
                "readOnlyRootFilesystem": True,
                "capabilities": {"drop": ["ALL"]},
            },
        }
        pod_context: dict[str, object] = {
            "runAsNonRoot": True,
            "runAsUser": _USER,
            "runAsGroup": _USER,
            "seccompProfile": {"type": "RuntimeDefault"},
        }
        spec: dict[str, object] = {
            "restartPolicy": "Never",
            "automountServiceAccountToken": False,
            "enableServiceLinks": False,
            "terminationGracePeriodSeconds": self._grace_seconds,
            "securityContext": pod_context,
            "containers": [container],
        }
        if self._cluster.service_account is not None:
            spec["serviceAccountName"] = self._cluster.service_account
        if self._cluster.node_selector:
            spec["nodeSelector"] = dict(self._cluster.node_selector)
        if self._network is not None:
            spec["initContainers"] = [self._network.probe_container(_USER)]
        deadline = self._deadline(request)
        if deadline is not None:
            spec["activeDeadlineSeconds"] = deadline
        volumes: list[object] = []
        mounts: list[object] = []
        if self._limits.scratch_bytes is not None:
            volumes.append(
                {
                    "name": _SCRATCH_VOLUME,
                    "emptyDir": {"medium": "Memory", "sizeLimit": str(self._limits.scratch_bytes)},
                }
            )
            mounts.append({"name": _SCRATCH_VOLUME, "mountPath": "/tmp"})
        if self._claim_ready:
            volumes.append(self._workspace_volume())
            mounts.append({"name": _WORKSPACE_VOLUME, "mountPath": _WORKSPACE})
            pod_context["fsGroup"] = _USER
            pod_context["fsGroupChangePolicy"] = "OnRootMismatch"
        if volumes:
            spec["volumes"] = volumes
            container["volumeMounts"] = mounts
        labels = {_OWNER_LABEL: sandbox_id, _EXECUTION_LABEL: execution_id}
        metadata = {"name": name, "namespace": self._cluster.namespace, "labels": labels}
        if not self._cluster.jobs:
            return {"apiVersion": "v1", "kind": "Pod", "metadata": metadata, "spec": spec}
        return {
            "apiVersion": "batch/v1",
            "kind": "Job",
            "metadata": metadata,
            "spec": {
                # One attempt only: a retried or replacement Pod would run the
                # workload again without its attached client.
                "backoffLimit": 0,
                "completions": 1,
                "parallelism": 1,
                "template": {"metadata": {"labels": dict(labels)}, "spec": spec},
            },
        }

    @override
    async def create_boundary(self, creation: BoundaryCreationRequest, /) -> Boundary:
        request = creation.execution
        sandbox_id = creation.sandbox_id
        execution_id = creation.execution_id
        register = creation.register
        name = f"isolattice-{execution_id}"
        if _DNS_LABEL.fullmatch(name) is None or _DNS_LABEL.fullmatch(sandbox_id) is None:
            raise SandboxBackendError("Isolattice identifiers are not valid Kubernetes names")
        manifest = json.dumps(self._manifest(request, name, sandbox_id, execution_id))
        kind = "Job" if self._cluster.jobs else "Pod"
        try:
            stdout, _, _ = await _invoke(
                self._cluster,
                f"{kind} creation",
                "create",
                "--filename=-",
                "--output=json",
                stdin=manifest.encode(),
            )
            try:
                pod = json_object(stdout, _PRODUCT, f"{kind} creation")
                metadata = mapping(pod.get("metadata"), _PRODUCT, f"{kind} metadata")
                uid = metadata.get("uid")
                if not isinstance(uid, str) or _UID.fullmatch(uid) is None:
                    raise SandboxBackendError(f"Kubernetes did not return a {kind} UID")
            except SandboxBackendError as error:
                raise CommandError(
                    f"Kubernetes returned an invalid {kind}", possibly_accepted=True
                ) from error
        except BaseException as error:
            raise_unknown_allocation(_PRODUCT, f"{kind} {name}", error)
        boundary = Boundary(uid, name, sandbox_id, execution_id)
        register(boundary)
        if self._cluster.jobs:
            self._validate_job(boundary, pod)
            pod = await self._await_job_pod(boundary)
        self._validate(boundary, pod, request)
        return boundary

    def _validate_job(self, boundary: Boundary, job: dict[str, object]) -> None:
        """Require the admitted Job to run exactly one attempt of one owned Pod."""
        metadata = mapping(job.get("metadata"), _PRODUCT, "Job metadata")
        labels = mapping(metadata.get("labels"), _PRODUCT, "Job labels")
        spec = mapping(job.get("spec"), _PRODUCT, "Job spec")
        selector = mapping(spec.get("selector") or {}, _PRODUCT, "Job selector")
        if (
            metadata.get("name") != boundary.name
            or metadata.get("namespace") != self._cluster.namespace
            or labels.get(_OWNER_LABEL) != boundary.sandbox_id
            or labels.get(_EXECUTION_LABEL) != boundary.execution_id
        ):
            raise SandboxCapabilityError("Kubernetes did not apply the owned Job identity")
        if (
            spec.get("backoffLimit") != 0
            or spec.get("completions") != 1
            or spec.get("parallelism") != 1
            or spec.get("suspend") is True
            or spec.get("manualSelector") is True
            or spec.get("completionMode") not in (None, "NonIndexed")
            or any(
                spec.get(key) is not None
                for key in (
                    "podFailurePolicy",
                    "backoffLimitPerIndex",
                    "maxFailedIndexes",
                    "successPolicy",
                )
            )
            or selector.get("matchLabels") != {_JOB_UID_LABEL: boundary.boundary_id}
            or selector.get("matchExpressions") not in (None, [])
        ):
            raise SandboxCapabilityError("Kubernetes did not apply the single-attempt Job controls")

    async def _job_pods(self, boundary: Boundary) -> list[tuple[str, str, dict[str, object]]]:
        """Return each Pod the Job controller created, after proving its ownership."""
        stdout, _, _ = await _invoke(
            self._cluster,
            "Job Pod listing",
            "get",
            "pods",
            f"--selector={_JOB_UID_LABEL}={boundary.boundary_id}",
            "--output=json",
        )
        items = json_object(stdout, _PRODUCT, "Job Pod listing").get("items")
        if not isinstance(items, list):
            raise SandboxBackendError("Kubernetes returned an invalid Pod list")
        pods: list[tuple[str, str, dict[str, object]]] = []
        for item in items:
            pod = mapping(item, _PRODUCT, "Pod")
            metadata = mapping(pod.get("metadata"), _PRODUCT, "Pod metadata")
            labels = mapping(metadata.get("labels"), _PRODUCT, "Pod labels")
            owners = metadata.get("ownerReferences")
            controllers = [
                owner
                for owner in (owners if isinstance(owners, list) else [])
                if isinstance(owner, dict) and owner.get("controller") is True
            ]
            name, uid = metadata.get("name"), metadata.get("uid")
            if (
                not isinstance(name, str)
                or _DNS_LABEL.fullmatch(name) is None
                or not isinstance(uid, str)
                or _UID.fullmatch(uid) is None
                or metadata.get("namespace") != self._cluster.namespace
                or labels.get(_OWNER_LABEL) != boundary.sandbox_id
                or labels.get(_EXECUTION_LABEL) != boundary.execution_id
                or len(controllers) != 1
                or controllers[0].get("kind") != "Job"
                or controllers[0].get("uid") != boundary.boundary_id
                or (self._strict_recovery and self._pods.get(boundary.boundary_id) != (name, uid))
            ):
                raise SandboxBackendError("refusing to operate on a Job Pod without ownership")
            pods.append((name, uid, pod))
        return pods

    async def _await_job_pod(self, boundary: Boundary) -> dict[str, object]:
        """Wait for the controller's one Pod and record it as the boundary's Pod."""
        try:
            async with asyncio.timeout(self._cluster.startup_timeout):
                while True:
                    pods = await self._job_pods(boundary)
                    if len(pods) > 1:
                        raise SandboxCapabilityError("Kubernetes created several Pods for one Job")
                    if pods:
                        name, uid, pod = pods[0]
                        self._pods[boundary.boundary_id] = (name, uid)
                        if self._recovery is not None:
                            await self._recovery.record_resource(
                                RecoveryResource("job-pod", name, uid, boundary.boundary_id)
                            )
                        return pod
                    if await self._inspect_job(boundary) is None:
                        raise SandboxExecutionError(
                            "the Kubernetes Job disappeared before it created a Pod"
                        )
                    await asyncio.sleep(0.25)
        except TimeoutError as error:
            raise SandboxExecutionError(
                "Kubernetes did not create the Job's Pod within the startup timeout"
            ) from error

    async def _inspect_job(self, boundary: Boundary) -> dict[str, object] | None:
        """Return the owned Job, or ``None`` when no Job with its UID exists."""
        stdout, _, _ = await _invoke(
            self._cluster,
            "Job inspection",
            "get",
            "job",
            boundary.name,
            "--ignore-not-found",
            "--output=json",
        )
        if not stdout.strip():
            return None
        job = json_object(stdout, _PRODUCT, "Job inspection")
        metadata = mapping(job.get("metadata"), _PRODUCT, "Job metadata")
        if metadata.get("uid") != boundary.boundary_id:
            raise SandboxBackendError("Kubernetes Job UID changed")
        labels = mapping(metadata.get("labels"), _PRODUCT, "Job labels")
        if (
            metadata.get("namespace") != self._cluster.namespace
            or (self._strict_recovery and metadata.get("name") != boundary.name)
            or labels.get(_OWNER_LABEL) != boundary.sandbox_id
            or labels.get(_EXECUTION_LABEL) != boundary.execution_id
        ):
            raise SandboxBackendError("refusing to operate on a Job without ownership labels")
        return job

    async def _inspect(self, boundary: Boundary) -> dict[str, object] | None:
        """Return the owned Pod, or ``None`` when no Pod with its UID exists."""
        reference = self._pod_ref(boundary)
        if reference is None:
            return None
        pod_name, pod_uid = reference
        stdout, _, _ = await _invoke(
            self._cluster,
            "Pod inspection",
            "get",
            "pod",
            pod_name,
            "--ignore-not-found",
            "--output=json",
        )
        if not stdout.strip():
            return None
        pod = json_object(stdout, _PRODUCT, "Pod inspection")
        metadata = mapping(pod.get("metadata"), _PRODUCT, "Pod metadata")
        if metadata.get("uid") != pod_uid:
            raise SandboxBackendError("Kubernetes Pod UID changed")
        labels = mapping(metadata.get("labels"), _PRODUCT, "Pod labels")
        if (
            metadata.get("namespace") != self._cluster.namespace
            or (self._strict_recovery and metadata.get("name") != pod_name)
            or labels.get(_OWNER_LABEL) != boundary.sandbox_id
            or labels.get(_EXECUTION_LABEL) != boundary.execution_id
        ):
            raise SandboxBackendError("refusing to operate on a Pod without ownership labels")
        return pod

    def _validate(
        self, boundary: Boundary, pod: dict[str, object], request: ExecutionRequest
    ) -> None:
        """Check the admitted Pod; mutating admission must not weaken any control."""
        metadata = mapping(pod.get("metadata"), _PRODUCT, "Pod metadata")
        labels = mapping(metadata.get("labels"), _PRODUCT, "Pod labels")
        if (
            metadata.get("name") != self._pod_name(boundary)
            or metadata.get("namespace") != self._cluster.namespace
            or labels.get(_OWNER_LABEL) != boundary.sandbox_id
            or labels.get(_EXECUTION_LABEL) != boundary.execution_id
        ):
            raise SandboxCapabilityError("Kubernetes did not apply the owned Pod identity")
        allowed = {_OWNER_LABEL: boundary.sandbox_id, _EXECUTION_LABEL: boundary.execution_id}
        if self._cluster.jobs:
            # The Job controller adds exactly these identity labels to its Pods.
            allowed |= {
                _JOB_UID_LABEL: boundary.boundary_id,
                _UNPREFIXED_JOB_UID_LABEL: boundary.boundary_id,
                _JOB_NAME_LABEL: boundary.name,
                _UNPREFIXED_JOB_NAME_LABEL: boundary.name,
            }
        if self._network is not None and any(
            allowed.get(key) != value for key, value in labels.items()
        ):
            raise SandboxCapabilityError(
                "Kubernetes changed Pod labels used to check additive NetworkPolicies"
            )
        self._labels[boundary.boundary_id] = {
            key: value for key, value in labels.items() if isinstance(value, str)
        }
        spec = mapping(pod.get("spec"), _PRODUCT, "Pod spec")
        context = mapping(spec.get("securityContext"), _PRODUCT, "Pod security context")
        seccomp = mapping(context.get("seccompProfile"), _PRODUCT, "Pod seccomp profile")
        if (
            spec.get("restartPolicy") != "Never"
            or spec.get("automountServiceAccountToken") is not False
            or spec.get("enableServiceLinks") is not False
            or any(spec.get(key) is True for key in ("hostNetwork", "hostPID", "hostIPC"))
            or spec.get("shareProcessNamespace") is True
            or spec.get("runtimeClassName") is not None
            or spec.get("terminationGracePeriodSeconds") != self._grace_seconds
            or spec.get("activeDeadlineSeconds") != self._deadline(request)
            or spec.get("ephemeralContainers") not in (None, [])
            or context.get("runAsNonRoot") is not True
            or context.get("runAsUser") != _USER
            or context.get("runAsGroup") != _USER
            or context.get("sysctls") not in (None, [])
            or seccomp != {"type": "RuntimeDefault"}
        ):
            raise SandboxCapabilityError("Kubernetes did not apply the required Pod isolation")
        accounts = (
            (self._cluster.service_account,)
            if self._cluster.service_account is not None
            else (None, "default")
        )
        if spec.get("serviceAccountName") not in accounts:
            raise SandboxCapabilityError("Kubernetes changed the Pod ServiceAccount")
        if self._cluster.node_selector:
            selector = mapping(spec.get("nodeSelector"), _PRODUCT, "Pod node selector")
            if any(selector.get(key) != value for key, value in self._cluster.node_selector):
                raise SandboxCapabilityError("Kubernetes dropped a configured node selector")
        init_containers = spec.get("initContainers") or []
        if self._network is None:
            if init_containers != []:
                raise SandboxCapabilityError("Kubernetes added an unexpected init container")
        elif not isinstance(init_containers, list) or len(init_containers) != 1:
            raise SandboxCapabilityError("Kubernetes changed the network probe init containers")
        else:
            self._network.validate_probe(
                mapping(init_containers[0], _PRODUCT, "network probe container"), _USER
            )
        expected_volumes: list[object] = []
        expected_mounts: list[object] = []
        volumes = spec.get("volumes") or []
        if not isinstance(volumes, list):
            raise SandboxCapabilityError("Kubernetes returned invalid Pod volumes")
        if self._limits.scratch_bytes is not None:
            expected_mounts.append({"name": _SCRATCH_VOLUME, "mountPath": "/tmp"})
            volume = mapping(volumes[0] if volumes else None, _PRODUCT, "scratch volume")
            empty_dir = mapping(volume.get("emptyDir"), _PRODUCT, "scratch emptyDir")
            if (
                set(volume) != {"name", "emptyDir"}
                or volume.get("name") != _SCRATCH_VOLUME
                or empty_dir.get("medium") != "Memory"
                or _quantity(empty_dir.get("sizeLimit")) != self._limits.scratch_bytes
            ):
                raise SandboxCapabilityError("Kubernetes changed the size-capped scratch volume")
            expected_volumes.append(volume)
        if self._claim_ready:
            expected_mounts.append({"name": _WORKSPACE_VOLUME, "mountPath": _WORKSPACE})
            expected_volumes.append(self._workspace_volume())
            if (
                context.get("fsGroup") != _USER
                or context.get("fsGroupChangePolicy") != "OnRootMismatch"
            ):
                raise SandboxCapabilityError("Kubernetes changed the workspace volume group")
        if volumes != expected_volumes:
            raise SandboxCapabilityError("Kubernetes added an unexpected Pod volume")
        containers = spec.get("containers")
        if not isinstance(containers, list) or len(containers) != 1:
            raise SandboxCapabilityError("Kubernetes added or removed Pod containers")
        container = mapping(containers[0], _PRODUCT, "Pod container")
        self._validate_container(container, request, boundary.execution_id, expected_mounts)

    def _validate_container(
        self,
        container: dict[str, object],
        request: ExecutionRequest,
        execution_id: str,
        expected_mounts: list[object],
    ) -> None:
        security = mapping(container.get("securityContext"), _PRODUCT, "container security")
        capabilities = mapping(security.get("capabilities"), _PRODUCT, "container capabilities")
        if (
            security.get("allowPrivilegeEscalation") is not False
            or security.get("privileged") is True
            or security.get("readOnlyRootFilesystem") is not True
            or capabilities.get("drop") != ["ALL"]
            or capabilities.get("add") not in (None, [])
            or security.get("procMount") not in (None, "Default")
            or security.get("runAsUser") not in (None, _USER)
            or security.get("runAsGroup") not in (None, _USER)
            or security.get("runAsNonRoot") is False
            or mapping(security.get("seccompProfile") or {}, _PRODUCT, "seccomp").get("type")
            not in (None, "RuntimeDefault")
        ):
            raise SandboxCapabilityError("Kubernetes weakened the container security context")
        command = _bootstrap.command(
            self._limits.checks(await_start=True), request.argv, execution_id
        )
        environment = [{"name": key, "value": value} for key, value in request.environment.items()]
        if (
            container.get("name") != _CONTAINER
            or container.get("image") != self._cluster.image
            or container.get("imagePullPolicy") != "Never"
            or string_list(container.get("command")) != list(command)
            or container.get("args") not in (None, [])
            or container.get("workingDir") != request.cwd
            or (container.get("env") or []) != environment
            or container.get("envFrom") not in (None, [])
            or container.get("stdin") is not True
            or container.get("stdinOnce") is not True
            or container.get("tty") is True
            or (container.get("volumeMounts") or []) != expected_mounts
            or container.get("volumeDevices") not in (None, [])
            or any(container.get(key) is not None for key in ("lifecycle", "startupProbe"))
        ):
            raise SandboxCapabilityError(
                "Kubernetes changed the requested image, command or execution controls"
            )
        resources = mapping(container.get("resources"), _PRODUCT, "container resources")
        expected = {
            "memory": Decimal(self._limits.memory_bytes)
            if self._limits.memory_bytes is not None
            else None,
            "cpu": Decimal(self._limits.millicpu) / 1000
            if self._limits.millicpu is not None
            else None,
        }
        for section in ("limits", "requests"):
            values = mapping(resources.get(section) or {}, _PRODUCT, f"container {section}")
            for key, value in expected.items():
                if value is not None and _quantity(values.get(key)) != value:
                    raise SandboxCapabilityError(
                        "Kubernetes did not apply the requested resource limits"
                    )

    async def _probe_state(self, boundary: Boundary) -> tuple[int | None, str]:
        """Return the probe exit code (``None`` while running) and its output."""
        pod = await self._inspect(boundary)
        if pod is None:
            raise SandboxExecutionError("Kubernetes Pod disappeared before the network probe")
        status = mapping(pod.get("status") or {}, _PRODUCT, "Pod status")
        statuses = status.get("initContainerStatuses")
        exit_code: int | None = None
        for item in statuses if isinstance(statuses, list) else []:
            if isinstance(item, dict) and item.get("name") == _network.PROBE_CONTAINER:
                state = mapping(item.get("state") or {}, _PRODUCT, "probe state")
                if "terminated" in state:
                    code = mapping(state["terminated"], _PRODUCT, "probe exit").get("exitCode")
                    exit_code = code if type(code) is int else -1
        stdout, _, returncode = await _invoke(
            self._cluster,
            "network probe output",
            "logs",
            self._pod_name(boundary),
            f"--container={_network.PROBE_CONTAINER}",
            accepted=(0, 1),
        )
        return exit_code, stdout.decode("utf-8", "replace") if returncode == 0 else ""

    async def _enforce_network(self, boundary: Boundary, network: _network.NetworkPlan) -> None:
        """Create the owned policy and wait until the probe observes it enforced."""
        while True:
            exit_code, output = await self._probe_state(boundary)
            if _network.REACHABLE in output.split():
                break
            if exit_code is not None:
                raise SandboxCapabilityError(
                    "Kubernetes network probe could not reach the API service before the "
                    "policy existed, so enforcement cannot be observed"
                )
            await asyncio.sleep(0.5)
        labels = {_OWNER_LABEL: boundary.sandbox_id, _EXECUTION_LABEL: boundary.execution_id}
        selector = {_EXECUTION_LABEL: boundary.execution_id}
        owner_kind, owner_api_version = ("Job", "batch/v1") if self._cluster.jobs else ("Pod", "v1")
        manifest = network.policy(
            name=boundary.name,
            namespace=self._cluster.namespace,
            labels=labels,
            selector=selector,
            owner_uid=boundary.boundary_id,
            owner_kind=owner_kind,
            owner_api_version=owner_api_version,
        )
        if self._recovery is not None:
            await self._recovery.record_resource(
                RecoveryResource(
                    "networkpolicy-intent", boundary.name, owner_id=boundary.boundary_id
                )
            )
        self._network_requested.add(boundary.boundary_id)
        self._network_pending.add(boundary.boundary_id)
        try:
            stdout, _, _ = await _invoke(
                self._cluster,
                "NetworkPolicy creation",
                "create",
                "--filename=-",
                "--output=json",
                stdin=json.dumps(manifest).encode(),
            )
            created = json_object(stdout, _PRODUCT, "NetworkPolicy creation")
            metadata = mapping(created.get("metadata"), _PRODUCT, "NetworkPolicy metadata")
            policy_uid = metadata.get("uid")
            if not isinstance(policy_uid, str) or _UID.fullmatch(policy_uid) is None:
                raise SandboxBackendError("Kubernetes did not return a valid NetworkPolicy UID")
        except BaseException as error:
            if isinstance(error, CommandError) and not error.possibly_accepted:
                self._network_pending.discard(boundary.boundary_id)
                self._network_requested.discard(boundary.boundary_id)
            raise_unknown_allocation(_PRODUCT, f"NetworkPolicy {boundary.name}", error)
        self._network_uids[boundary.boundary_id] = policy_uid
        self._network_pending.remove(boundary.boundary_id)
        owners = metadata.get("ownerReferences")
        if (
            metadata.get("name") != boundary.name
            or metadata.get("namespace") != self._cluster.namespace
            or owners
            != [
                {
                    "apiVersion": owner_api_version,
                    "kind": owner_kind,
                    "name": boundary.name,
                    "uid": boundary.boundary_id,
                }
            ]
        ):
            raise SandboxCapabilityError(
                f"Kubernetes did not bind the NetworkPolicy to the {owner_kind}"
            )
        if self._recovery is not None:
            admitted_labels = mapping(metadata.get("labels"), _PRODUCT, "NetworkPolicy labels")
            if (
                admitted_labels.get(_OWNER_LABEL) != boundary.sandbox_id
                or admitted_labels.get(_EXECUTION_LABEL) != boundary.execution_id
            ):
                raise SandboxCapabilityError("Kubernetes did not apply NetworkPolicy ownership")
            await self._recovery.record_resource(
                RecoveryResource("networkpolicy", boundary.name, policy_uid, boundary.boundary_id)
            )
        network.validate_policy(created, selector)
        labels = self._labels.get(boundary.boundary_id, labels)
        await self._reject_additive_policies(policy_uid, labels)
        while True:
            exit_code, output = await self._probe_state(boundary)
            if exit_code is not None:
                break
            await asyncio.sleep(0.5)
        if exit_code != 0 or _network.ENFORCED not in output.split():
            raise SandboxCapabilityError(
                "Kubernetes network probe did not observe the owned NetworkPolicy enforced"
            )
        await self._reject_additive_policies(policy_uid, labels)

    async def _reject_additive_policies(self, policy_uid: str, labels: dict[str, str]) -> None:
        stdout, _, _ = await _invoke(
            self._cluster, "NetworkPolicy listing", "get", "networkpolicies", "--output=json"
        )
        items = json_object(stdout, _PRODUCT, "NetworkPolicy listing").get("items")
        if not isinstance(items, list):
            raise SandboxBackendError("Kubernetes returned an invalid NetworkPolicy list")
        found = False
        for item in items:
            policy = mapping(item, _PRODUCT, "NetworkPolicy")
            metadata = mapping(policy.get("metadata"), _PRODUCT, "NetworkPolicy metadata")
            if metadata.get("uid") == policy_uid:
                found = True
                continue
            spec = mapping(policy.get("spec") or {}, _PRODUCT, "NetworkPolicy spec")
            if _network.selector_matches(spec.get("podSelector"), labels):
                raise SandboxCapabilityError(
                    f"NetworkPolicy {metadata.get('name')!r} also selects the sandbox Pod; "
                    "allow rules are additive, so the namespace must be dedicated"
                )
        if not found:
            raise SandboxCapabilityError("the owned NetworkPolicy disappeared before exec")

    @override
    async def start_boundary(self, start: BoundaryStartRequest, /) -> asyncio.subprocess.Process:
        boundary = start.boundary
        request = start.execution
        boundary.start_requested = True
        driver = _KubernetesDriver(self._cluster, self, boundary)
        try:
            async with asyncio.timeout(
                self._cluster.startup_timeout + self._cluster.command_timeout
            ):
                if self._network is not None:
                    await self._enforce_network(boundary, self._network)
                observation = await driver.observe()
                while observation.state is BoundaryState.CREATED:
                    await asyncio.sleep(0.25)
                    observation = await driver.observe()
                for _ in range(_ATTACH_ATTEMPTS):
                    if observation.state is not BoundaryState.RUNNING:
                        break
                    process = await self._attach(boundary, request)
                    if process is not None:
                        return process
                    await asyncio.sleep(0.5)
                    observation = await driver.observe()
        except TimeoutError as error:
            raise SandboxExecutionError(
                "Kubernetes workload did not start within the startup timeout"
            ) from error
        raise await self._startup_failure(boundary)

    async def _attach(
        self, boundary: Boundary, request: ExecutionRequest
    ) -> asyncio.subprocess.Process | None:
        """Attach and release the gated prelude; ``None`` if attach ended before output.

        The kubelet can report a running container before its attach endpoint
        knows it. The prelude consumes nothing before the start line, so an
        attach that ended without any output may be retried.
        """
        expected = _bootstrap.marker(boundary.execution_id)
        process: asyncio.subprocess.Process | None = None
        failure: BaseException | None = None
        try:
            process = await self._cluster.runner.spawn(
                CommandRequest(
                    self._cluster.command(
                        "attach",
                        self._pod_name(boundary),
                        f"--container={_CONTAINER}",
                        "--stdin",
                        "--quiet",
                        f"--pod-running-timeout={math.ceil(self._cluster.startup_timeout)}s",
                    ),
                    stdin=True,
                )
            )
            if process.stdin is None or process.stdout is None:
                raise SandboxBackendError("Kubernetes attach client has no stdin or output pipe")
            try:
                # The prelude blocks after verification until this start line arrives,
                # so no workload output is produced before the client is attached.
                process.stdin.write(expected)
                await process.stdin.drain()
            except (BrokenPipeError, ConnectionResetError):
                pass  # the attach already ended; the read below reports it
            if await process.stdout.readexactly(len(expected)) != expected:
                raise SandboxCapabilityError(
                    "Kubernetes workload prelude did not verify kernel isolation before exec"
                )
            if request.stdin is None:
                process.stdin.close()
                await process.stdin.wait_closed()
            return process
        except asyncio.IncompleteReadError as error:
            if error.partial:
                failure = SandboxCapabilityError(
                    "Kubernetes workload prelude output ended before the start marker"
                )
                failure.__cause__ = error
        except OSError as error:
            failure = SandboxExecutionError(
                f"Kubernetes attach startup failed: {type(error).__name__}"
            )
            failure.__cause__ = error
        except BaseException as error:
            failure = error
        cleanup = (
            await settle(asyncio.create_task(reap_client(process, _PRODUCT)))
            if process is not None
            else None
        )
        raise_combined(
            "Kubernetes attach startup and cleanup failed",
            failure,
            cleanup.error if cleanup is not None else None,
            cleanup.interrupted if cleanup is not None else None,
        )
        return None

    async def _startup_failure(self, boundary: Boundary) -> Exception:
        try:
            observation = await self._settled(boundary)
        except SandboxBackendError as error:
            return error
        if observation.exit_code == _bootstrap.FAILURE_EXIT:
            return SandboxCapabilityError(
                "Kubernetes workload prelude rejected the kernel-reported isolation or limits"
            )
        return SandboxExecutionError("Kubernetes attach ended before the workload started")

    async def _settled(self, boundary: Boundary) -> Observation:
        """Wait for the kubelet to publish a terminal container state."""
        driver = _KubernetesDriver(self._cluster, self, boundary)
        loop = asyncio.get_running_loop()
        end = loop.time() + self._cluster.command_timeout
        while True:
            observation = await driver.observe()
            if observation.state is BoundaryState.EXITED or loop.time() >= end:
                return observation
            await asyncio.sleep(0.25)

    @override
    async def workload_exited(self, boundary: Boundary) -> None:
        # The container stops with its init process, which ends the attach stream.
        return None

    @override
    async def exit_code(self, query: ExitCodeRequest, /) -> int:
        boundary = query.boundary
        client_exit_code = query.client_exit_code
        if client_exit_code != 0:
            raise SandboxExecutionError(
                "Kubernetes attach failed; workload output may be incomplete"
            )
        observation = await self._settled(boundary)
        if observation.state is not BoundaryState.EXITED or observation.exit_code is None:
            raise SandboxExecutionError("Kubernetes attach ended without a terminated container")
        return observation.exit_code

    @override
    async def terminate(self, termination: BoundaryTerminationRequest, /) -> TerminationReport:
        boundary = termination.boundary
        policy = termination.policy
        force_requested = termination.force_requested
        report = await terminate_boundary(
            DriverTerminationRequest(
                _KubernetesDriver(self._cluster, self, boundary),
                policy,
                force_requested,
                progress=boundary.termination_progress,
            )
        )
        try:
            await self._release_network(boundary)
        except (SandboxBackendError, TimeoutError) as error:
            raise TerminationVerificationError(
                "Pod is gone but NetworkPolicy release could not be verified",
                TerminationReport(
                    boundary_id=boundary.boundary_id,
                    attempts=report.attempts,
                    observations=report.observations,
                    state="unknown",
                    resources_released=False,
                ),
            ) from error
        return report

    async def _release_network(self, boundary: Boundary) -> None:
        """Release policies only after the Pod is confirmed gone, never over live work."""
        if boundary.boundary_id in self._network_pending:
            raise TerminationVerificationError(
                "Kubernetes NetworkPolicy allocation remains uncertain without its original UID"
            )
        if boundary.boundary_id not in self._network_requested:
            return
        async with asyncio.timeout(self._cluster.command_timeout):
            while True:
                uid = await self._inspect_network(boundary)
                if uid is None:
                    break
                options = {
                    "apiVersion": "v1",
                    "kind": "DeleteOptions",
                    "preconditions": {"uid": uid},
                }
                path = (
                    f"/apis/networking.k8s.io/v1/namespaces/{self._cluster.namespace}"
                    f"/networkpolicies/{boundary.name}"
                )
                _, stderr, returncode = await _invoke(
                    self._cluster,
                    "NetworkPolicy deletion",
                    "delete",
                    f"--raw={path}",
                    "--filename=-",
                    stdin=json.dumps(options).encode(),
                    accepted=(0, 1),
                )
                if returncode != 0 and _status_error(stderr) is None:
                    raise SandboxBackendError(
                        "Kubernetes rejected the UID-preconditioned NetworkPolicy deletion"
                    )
                await asyncio.sleep(0.25)
        self._network_requested.discard(boundary.boundary_id)
        self._network_uids.pop(boundary.boundary_id, None)

    async def _inspect_network(self, boundary: Boundary) -> str | None:
        stdout, _, _ = await _invoke(
            self._cluster,
            "NetworkPolicy reconciliation",
            "get",
            "networkpolicy",
            boundary.name,
            "--ignore-not-found",
            "--output=json",
        )
        if not stdout.strip():
            return None
        policy = json_object(stdout, _PRODUCT, "NetworkPolicy reconciliation")
        metadata = mapping(policy.get("metadata"), _PRODUCT, "NetworkPolicy metadata")
        uid = metadata.get("uid")
        known = self._network_uids.get(boundary.boundary_id)
        if not isinstance(uid, str) or not uid or known is None or uid != known:
            raise SandboxBackendError(
                "cannot verify the original UID of a Kubernetes NetworkPolicy"
            )
        labels = mapping(metadata.get("labels"), _PRODUCT, "NetworkPolicy labels")
        owner_kind, owner_version = ("Job", "batch/v1") if self._cluster.jobs else ("Pod", "v1")
        if (
            metadata.get("name") != boundary.name
            or metadata.get("namespace") != self._cluster.namespace
            or labels.get(_OWNER_LABEL) != boundary.sandbox_id
            or labels.get(_EXECUTION_LABEL) != boundary.execution_id
            or metadata.get("ownerReferences")
            != [
                {
                    "apiVersion": owner_version,
                    "kind": owner_kind,
                    "name": boundary.name,
                    "uid": boundary.boundary_id,
                }
            ]
        ):
            raise SandboxBackendError("cannot verify Kubernetes NetworkPolicy ownership")
        return uid


class _KubernetesDriver(TerminationDriver):
    # Stopping a Pod is a UID-preconditioned deletion, which also releases it.
    signal_releases = True

    def __init__(self, cluster: _Cluster, session: _KubernetesSession, boundary: Boundary) -> None:
        self._cluster = cluster
        self._session = session
        self._boundary = boundary
        self.boundary_id = boundary.boundary_id
        self.start_requested = boundary.start_requested

    @override
    async def observe(self) -> Observation:
        if self._cluster.jobs:
            pods = await self._session._job_pods(self._boundary)
            if len(pods) > 1:
                return Observation(BoundaryState.UNKNOWN, detail="several Pods for one Job")
            if not pods:
                if await self._session._inspect_job(self._boundary) is None:
                    return Observation(BoundaryState.ABSENT)
                # The Job exists without a Pod: none started yet, or it was released.
                return Observation(BoundaryState.CREATED)
            pod = pods[0][2]
        else:
            pod = await self._session._inspect(self._boundary)
            if pod is None:
                return Observation(BoundaryState.ABSENT)
        status = mapping(pod.get("status") or {}, _PRODUCT, "Pod status")
        statuses = status.get("containerStatuses")
        if not isinstance(statuses, list):
            statuses = []
        matching = [
            item for item in statuses if isinstance(item, dict) and item.get("name") == _CONTAINER
        ]
        if len(matching) > 1:
            return Observation(BoundaryState.UNKNOWN, detail="duplicate container status")
        state = mapping(matching[0].get("state") or {}, _PRODUCT, "state") if matching else {}
        if "running" in state:
            return Observation(BoundaryState.RUNNING)
        if "terminated" in state:
            code = mapping(state["terminated"], _PRODUCT, "terminated state").get("exitCode")
            if type(code) is int:
                return Observation(BoundaryState.EXITED, code)
            return Observation(BoundaryState.UNKNOWN, detail="terminated without an exit code")
        if set(state) <= {"waiting"}:
            # Never started (pending, waiting or rejected by the kubelet); deletion
            # prevents a later start and is only confirmed after the kubelet stops it.
            return Observation(BoundaryState.CREATED)
        return Observation(BoundaryState.UNKNOWN, detail="Kubernetes returned an uncertain state")

    async def _delete(self, grace_seconds: int | None) -> None:
        namespace = self._cluster.namespace
        if not self._cluster.jobs:
            await self._delete_object(
                "Pod",
                f"/api/v1/namespaces/{namespace}/pods/{self._boundary.name}",
                self.boundary_id,
                grace_seconds,
                "Background",
            )
            return
        # The Job goes first, so its controller cannot create a replacement Pod;
        # each owned Pod is then deleted directly with the requested grace period.
        await self._delete_object(
            "Job",
            f"/apis/batch/v1/namespaces/{namespace}/jobs/{self._boundary.name}",
            self.boundary_id,
            grace_seconds,
            "Foreground",
        )
        for name, uid, _ in await self._session._job_pods(self._boundary):
            await self._delete_object(
                "Pod",
                f"/api/v1/namespaces/{namespace}/pods/{name}",
                uid,
                grace_seconds,
                "Background",
            )

    async def _delete_object(
        self, kind: str, path: str, uid: str, grace_seconds: int | None, propagation: str
    ) -> None:
        options: dict[str, object] = {
            "apiVersion": "v1",
            "kind": "DeleteOptions",
            "preconditions": {"uid": uid},
            "propagationPolicy": propagation,
        }
        if grace_seconds is not None:
            options["gracePeriodSeconds"] = grace_seconds
        _, stderr, returncode = await _invoke(
            self._cluster,
            f"{kind} deletion",
            "delete",
            f"--raw={path}",
            "--filename=-",
            stdin=json.dumps(options).encode(),
            accepted=(0, 1),
        )
        # NotFound or a UID-precondition conflict both mean this object no longer exists.
        if returncode != 0 and _status_error(stderr) is None:
            raise SandboxBackendError(f"Kubernetes rejected the UID-preconditioned {kind} deletion")

    @override
    async def signal(self, request: TerminationSignalRequest, /) -> None:
        if not isinstance(request, TerminationSignalRequest):
            raise TypeError("request must be a TerminationSignalRequest")
        force = request.force
        # The kubelet sends SIGTERM, then SIGKILL after the grace period; a forced stop
        # shortens it to one second without bypassing kubelet confirmation.
        await self._delete(1 if force else None)

    @override
    async def remove(self) -> None:
        await self._delete(None)
        loop = asyncio.get_running_loop()
        end = loop.time() + self._cluster.command_timeout
        while await self.exists():
            if loop.time() >= end:
                raise SandboxBackendError("Kubernetes has not confirmed the Pod deletion")
            await asyncio.sleep(0.25)

    @override
    async def exists(self) -> bool:
        if self._cluster.jobs:
            return bool(await self._session._job_pods(self._boundary)) or (
                await self._session._inspect_job(self._boundary) is not None
            )
        return await self._session._inspect(self._boundary) is not None
