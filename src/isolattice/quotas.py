"""Admission control: tenant quotas enforced before any backend work.

A :class:`ResourceController` sees every instance a :class:`~isolattice.Sandbox`
creates as a :class:`ResourceClaim` and either admits it or raises
:class:`~isolattice.SandboxQuotaError`. Claims come from the policy's enforced
limits, so a controller accounts for what backends guarantee, not for observed
usage. Controllers are in-process; a fleet-wide quota needs a shared controller
implementation.
"""

from __future__ import annotations

import asyncio
import math
import re
from abc import abstractmethod
from dataclasses import dataclass

from .contracts import ExtensionPoint
from .errors import SandboxQuotaError
from .models import SandboxPolicy

__all__ = [
    "QuotaConfiguration",
    "QuotaResourceController",
    "QuotaUsageRequest",
    "ResourceClaim",
    "ResourceClaimRequest",
    "ResourceController",
]

_TENANT = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}\Z")


@dataclass(frozen=True, slots=True)
class ResourceClaim:
    """The enforced resources one sandbox instance may consume.

    A ``None`` field means the policy sets no limit for that resource, so the
    instance's consumption of it is unbounded.

    Attributes:
        tenant: The tenant the owning :class:`~isolattice.Sandbox` was created for.
        sandbox_id: The instance being admitted.
        memory_bytes: Maximum memory across every concurrent execution.
        cpu_cores: Maximum CPU across every concurrent execution.
        processes: Maximum processes across every concurrent execution.
    """

    tenant: str
    sandbox_id: str
    memory_bytes: int | None
    cpu_cores: float | None
    processes: int | None

    def __post_init__(self) -> None:
        validate_tenant(self.tenant)
        if not isinstance(self.sandbox_id, str) or not self.sandbox_id:
            raise ValueError("sandbox_id must be a nonempty string")
        for name in ("memory_bytes", "processes"):
            value = getattr(self, name)
            if value is not None and (type(value) is not int or value <= 0):
                raise ValueError(f"{name} must be a positive integer or None")
        if self.cpu_cores is not None and (
            isinstance(self.cpu_cores, bool)
            or not isinstance(self.cpu_cores, (int, float))
            or not math.isfinite(self.cpu_cores)
            or self.cpu_cores <= 0
        ):
            raise ValueError("cpu_cores must be a positive number or None")

    @classmethod
    def from_policy(cls, request: ResourceClaimRequest, /) -> ResourceClaim:
        """Derive the worst-case claim a policy permits.

        An instance budget bounds every concurrent execution together; otherwise
        each per-execution limit is multiplied by ``max_concurrent_executions``.
        """
        if not isinstance(request, ResourceClaimRequest):
            raise TypeError("request must be a ResourceClaimRequest")
        tenant, sandbox_id, policy = request.tenant, request.sandbox_id, request.policy
        budget = policy.instance_budget
        concurrency = policy.max_concurrent_executions

        def scaled[T: (int, float)](per_execution: T | None, aggregate: T | None) -> T | None:
            if aggregate is not None:
                return aggregate
            return None if per_execution is None else per_execution * concurrency

        return cls(
            tenant=tenant,
            sandbox_id=sandbox_id,
            memory_bytes=scaled(policy.memory_bytes, budget.memory_bytes if budget else None),
            cpu_cores=scaled(policy.cpu_cores, budget.cpu_cores if budget else None),
            processes=scaled(policy.process_limit, budget.process_limit if budget else None),
        )


@dataclass(frozen=True, slots=True)
class ResourceClaimRequest:
    """The instance whose worst-case claim :meth:`ResourceClaim.from_policy` derives.

    Attributes:
        tenant: The tenant the instance is charged to.
        sandbox_id: The instance being admitted.
        policy: The policy whose limits bound the claim.
    """

    tenant: str
    sandbox_id: str
    policy: SandboxPolicy

    def __post_init__(self) -> None:
        validate_tenant(self.tenant)
        if not isinstance(self.sandbox_id, str) or not self.sandbox_id:
            raise ValueError("sandbox_id must be a nonempty string")
        if not isinstance(self.policy, SandboxPolicy):
            raise TypeError("policy must be a SandboxPolicy")


def validate_tenant(tenant: object) -> str:
    """Return ``tenant`` if it is a valid tenant name, else raise ``ValueError``."""
    if not isinstance(tenant, str) or _TENANT.match(tenant) is None:
        raise ValueError("tenant must be 1-128 characters of letters, digits, '_', '.', ':' or '-'")
    return tenant


@dataclass(frozen=True, slots=True)
class QuotaUsageRequest:
    """The tenant whose usage :meth:`QuotaResourceController.usage` reports.

    Attributes:
        tenant: The tenant name; see :func:`validate_tenant`.

    Raises:
        TypeError: If ``tenant`` is not a string.
        ValueError: If ``tenant`` is not a valid tenant name.
    """

    tenant: str

    def __post_init__(self) -> None:
        if not isinstance(self.tenant, str):
            raise TypeError("tenant must be a string")
        validate_tenant(self.tenant)


class ResourceController(ExtensionPoint):
    """Admit or refuse sandbox instances before their backend is prepared.

    ``acquire`` runs before ``Backend.prepare`` and must leave no reservation
    behind when it raises. ``release`` runs after verified cleanup. A failed
    release must be safe to retry for the same claim without returning quota
    twice; an uncertain outcome must be reconciled, not reported as success.
    An instance whose cleanup fails keeps its claim, because its resources may
    still be held.
    """

    @abstractmethod
    async def acquire(self, claim: ResourceClaim) -> None:
        """Reserve ``claim`` or raise :class:`~isolattice.SandboxQuotaError`."""

    @abstractmethod
    async def release(self, claim: ResourceClaim) -> None:
        """Return a claim previously admitted by :meth:`acquire`."""


@dataclass(slots=True)
class _Usage:
    instances: int = 0
    memory_bytes: int = 0
    cpu_cores: float = 0.0
    processes: int = 0


@dataclass(frozen=True, slots=True)
class QuotaConfiguration:
    """Per-tenant quotas for :class:`QuotaResourceController`; set at least one.

    Attributes:
        max_instances: Concurrent instances per tenant.
        max_memory_bytes: Total claimed memory per tenant.
        max_cpu_cores: Total claimed CPU per tenant.
        max_processes: Total claimed processes per tenant.
    """

    max_instances: int | None = None
    max_memory_bytes: int | None = None
    max_cpu_cores: float | None = None
    max_processes: int | None = None

    def __post_init__(self) -> None:
        for name in ("max_instances", "max_memory_bytes", "max_processes"):
            value = getattr(self, name)
            if value is not None and (type(value) is not int or value <= 0):
                raise ValueError(f"{name} must be a positive integer or None")
        cpu = self.max_cpu_cores
        if cpu is not None and (
            isinstance(cpu, bool)
            or not isinstance(cpu, (int, float))
            or not math.isfinite(cpu)
            or cpu <= 0
        ):
            raise ValueError("max_cpu_cores must be a positive number or None")
        if (
            self.max_instances is None
            and self.max_memory_bytes is None
            and cpu is None
            and self.max_processes is None
        ):
            raise ValueError("a quota controller must set at least one quota")


class QuotaResourceController(ResourceController):
    """Per-tenant quotas on instances and on the resources their policies permit.

    Every limit applies separately to each tenant. When a resource has a quota, a
    claim without a limit for it is refused, since unbounded use cannot be counted.

    Args:
        configuration: The quotas; see :class:`QuotaConfiguration`.
    """

    def __init__(self, configuration: QuotaConfiguration, /) -> None:
        if not isinstance(configuration, QuotaConfiguration):
            raise TypeError("configuration must be a QuotaConfiguration")
        self._max_instances = configuration.max_instances
        self._max_memory = configuration.max_memory_bytes
        self._max_cpu = configuration.max_cpu_cores
        self._max_processes = configuration.max_processes
        self._usage: dict[str, _Usage] = {}
        self._claims: dict[str, ResourceClaim] = {}
        self._lock = asyncio.Lock()

    def usage(self, request: QuotaUsageRequest, /) -> tuple[int, int, float, int]:
        """Return ``(instances, memory_bytes, cpu_cores, processes)`` held by the tenant."""
        if not isinstance(request, QuotaUsageRequest):
            raise TypeError("request must be a QuotaUsageRequest")
        current = self._usage.get(request.tenant, _Usage())
        return (current.instances, current.memory_bytes, current.cpu_cores, current.processes)

    async def acquire(self, claim: ResourceClaim) -> None:
        """Admit ``claim`` if every quota of its tenant still has room."""
        if not isinstance(claim, ResourceClaim):
            raise TypeError("claim must be a ResourceClaim")
        async with self._lock:
            if claim.sandbox_id in self._claims:
                raise ValueError("this sandbox instance already holds a claim")
            current = self._usage.get(claim.tenant, _Usage())
            reasons: list[str] = []
            if self._max_instances is not None and current.instances + 1 > self._max_instances:
                reasons.append(f"instances {self._max_instances}")
            for label, quota, used, wanted in (
                ("memory_bytes", self._max_memory, current.memory_bytes, claim.memory_bytes),
                ("cpu_cores", self._max_cpu, current.cpu_cores, claim.cpu_cores),
                ("processes", self._max_processes, current.processes, claim.processes),
            ):
                if quota is None:
                    continue
                if wanted is None:
                    reasons.append(f"{label} is unbounded but has a quota of {quota}")
                elif used + wanted > quota + 1e-9:
                    reasons.append(f"{label} {quota}")
            if reasons:
                raise SandboxQuotaError(
                    f"tenant {claim.tenant!r} quota exceeded: {', '.join(reasons)}"
                )
            current.instances += 1
            current.memory_bytes += claim.memory_bytes or 0
            current.cpu_cores += claim.cpu_cores or 0.0
            current.processes += claim.processes or 0
            self._usage[claim.tenant] = current
            self._claims[claim.sandbox_id] = claim

    async def release(self, claim: ResourceClaim) -> None:
        """Return ``claim``; releasing an unknown claim raises ``ValueError``."""
        if not isinstance(claim, ResourceClaim):
            raise TypeError("claim must be a ResourceClaim")
        async with self._lock:
            if self._claims.get(claim.sandbox_id) != claim:
                raise ValueError("this claim was not acquired from this controller")
            del self._claims[claim.sandbox_id]
            current = self._usage[claim.tenant]
            current.instances -= 1
            current.memory_bytes -= claim.memory_bytes or 0
            current.cpu_cores = max(0.0, current.cpu_cores - (claim.cpu_cores or 0.0))
            current.processes -= claim.processes or 0
            if current.instances == 0:
                del self._usage[claim.tenant]
