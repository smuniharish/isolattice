"""Backend resolution: choose one backend that can enforce a policy.

A :class:`BackendResolver` picks one of the backends an application constructed.
Resolution is advisory: the chosen backend's ``prepare()`` still validates the
whole policy and refuses anything it cannot enforce, so a resolver can narrow the
choice but never weaken a requirement.
"""

from __future__ import annotations

import asyncio
from abc import abstractmethod
from collections.abc import Sequence
from dataclasses import dataclass
from typing import ClassVar

from .backend import Backend
from .contracts import ExtensionPoint
from .errors import SandboxCapabilityError
from .models import (
    BackendReport,
    Capability,
    CapabilityState,
    EvidenceFreshness,
    SandboxPolicy,
)

__all__ = [
    "BackendResolver",
    "BackendSelectionRequest",
    "Candidate",
    "CapabilityResolver",
    "CapabilityResolverConfiguration",
    "CompatibilityRequest",
    "PolicyRequirement",
    "ResolutionRequest",
    "policy_compatibility",
    "select_backend",
]

MAX_CANDIDATES = 64
MAX_REASON = 300


def _evidence_age(value: object) -> None:
    if value is not None and (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not value > 0
        or value == float("inf")
    ):
        raise ValueError("max_evidence_age must be a positive, finite number of seconds")


@dataclass(frozen=True, slots=True)
class PolicyRequirement:
    """A policy a backend must satisfy, with an optional evidence-age bound.

    Attributes:
        policy: The policy whose required capabilities are checked.
        max_evidence_age: Refuse evidence older than this many seconds (or stamped
            in the future); ``None`` accepts evidence of any age.
        now: The reference wall-clock time; ``None`` uses ``time.time()``.
    """

    policy: SandboxPolicy
    max_evidence_age: float | None = None
    now: float | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.policy, SandboxPolicy):
            raise TypeError("policy must be a SandboxPolicy")
        _evidence_age(self.max_evidence_age)
        if self.now is not None:
            EvidenceFreshness(1.0, self.now)


@dataclass(frozen=True, slots=True)
class CompatibilityRequest:
    """A discovery report to check against a policy requirement.

    Attributes:
        requirement: The policy and evidence-age bound.
        report: The backend discovery report.
    """

    requirement: PolicyRequirement
    report: BackendReport

    def __post_init__(self) -> None:
        if not isinstance(self.requirement, PolicyRequirement):
            raise TypeError("requirement must be a PolicyRequirement")
        if not isinstance(self.report, BackendReport):
            raise TypeError("report must be a BackendReport")


def policy_compatibility(request: CompatibilityRequest, /) -> tuple[str, ...]:
    """Explain why ``request.report`` cannot satisfy the policy; empty when it can.

    Only required capabilities are checked; preferences never make a backend
    incompatible. With ``max_evidence_age``, evidence older than that many seconds
    (or stamped in the future) is refused as stale.
    """
    if not isinstance(request, CompatibilityRequest):
        raise TypeError("request must be a CompatibilityRequest")
    requirement, report = request.requirement, request.report
    if not report.available:
        return (f"unavailable: {report.error or 'no reason reported'}",)
    reasons: list[str] = []
    max_age, now = requirement.max_evidence_age, requirement.now
    if max_age is not None and not report.is_fresh(EvidenceFreshness(max_age, now)):
        reasons.append(f"evidence is {report.age(now=now):.0f}s old, beyond the {max_age}s limit")
    for capability in requirement.policy.required_capabilities:
        evidence = report.capabilities.get(capability)
        if evidence is None:
            reasons.append(f"{capability.value} has no evidence")
        elif evidence.state is not CapabilityState.SUPPORTED:
            reasons.append(f"{capability.value} is {evidence.state.value}")
    return tuple(reasons)


def unmet_preferences(policy: SandboxPolicy, report: BackendReport) -> tuple[Capability, ...]:
    """Return the policy's preferred capabilities that ``report`` does not support."""
    return tuple(
        capability
        for capability in policy.preferred_capabilities
        if (evidence := report.capabilities.get(capability)) is None
        or evidence.state is not CapabilityState.SUPPORTED
    )


@dataclass(frozen=True, slots=True)
class Candidate:
    """One backend and the discovery report it produced, or why discovery failed."""

    backend: Backend
    report: BackendReport | None
    error: str | None = None

    def unsatisfied(self, requirement: PolicyRequirement, /) -> tuple[str, ...]:
        """Return why this candidate cannot satisfy ``requirement``; empty when it can."""
        if not isinstance(requirement, PolicyRequirement):
            raise TypeError("requirement must be a PolicyRequirement")
        if self.report is None:
            return (f"discovery failed: {self.error}",)
        return policy_compatibility(CompatibilityRequest(requirement, self.report))


@dataclass(frozen=True, slots=True)
class ResolutionRequest:
    """The policy and discovered candidates passed to a :class:`BackendResolver`.

    Attributes:
        policy: The policy the chosen backend must enforce.
        candidates: Every candidate with its report, in the caller's order;
            normalized to a tuple.
    """

    policy: SandboxPolicy
    candidates: Sequence[Candidate]

    def __post_init__(self) -> None:
        if not isinstance(self.policy, SandboxPolicy):
            raise TypeError("policy must be a SandboxPolicy")
        if isinstance(self.candidates, (str, bytes)) or not isinstance(self.candidates, Sequence):
            raise TypeError("candidates must be a sequence of Candidate")
        candidates = tuple(self.candidates)
        if not all(isinstance(candidate, Candidate) for candidate in candidates):
            raise TypeError("candidates must contain Candidate values")
        object.__setattr__(self, "candidates", candidates)


class BackendResolver(ExtensionPoint):
    """Choose a backend for a policy from discovered candidates.

    Implementations receive every candidate with its report, in the caller's
    order, and must return one of the given backends or raise
    ``SandboxCapabilityError``. They must not construct new backends.
    """

    contract_version: ClassVar[int] = 3

    @abstractmethod
    async def resolve(self, request: ResolutionRequest, /) -> Backend:
        """Return the backend to use, or raise ``SandboxCapabilityError``."""


@dataclass(frozen=True, slots=True)
class CapabilityResolverConfiguration:
    """Configuration for :class:`CapabilityResolver`.

    Attributes:
        prefer: Capabilities that are not required but break ties: among the
            candidates satisfying the policy, the one supporting the most preferred
            capabilities wins, and earlier candidates win equal counts. The policy's
            own ``preferred_capabilities`` are added to this list. Normalized to a
            tuple without duplicates.
        max_evidence_age: Refuse candidates whose discovery evidence is older than
            this many seconds.
    """

    prefer: Sequence[Capability] = ()
    max_evidence_age: float | None = None

    def __post_init__(self) -> None:
        if isinstance(self.prefer, (str, bytes)) or not all(
            isinstance(item, Capability) for item in self.prefer
        ):
            raise TypeError("prefer must be a sequence of Capability values")
        _evidence_age(self.max_evidence_age)
        object.__setattr__(self, "prefer", tuple(dict.fromkeys(self.prefer)))


class CapabilityResolver(BackendResolver):
    """Select the first available candidate that supports every required capability.

    Args:
        configuration: Tie-breaking preferences and evidence-age bound; defaults to
            ``CapabilityResolverConfiguration()``.
    """

    def __init__(self, configuration: CapabilityResolverConfiguration | None = None, /) -> None:
        if configuration is None:
            configuration = CapabilityResolverConfiguration()
        if not isinstance(configuration, CapabilityResolverConfiguration):
            raise TypeError("configuration must be a CapabilityResolverConfiguration")
        self._prefer = tuple(configuration.prefer)
        self._max_age = configuration.max_evidence_age

    def _score(self, policy: SandboxPolicy, candidate: Candidate) -> int:
        assert candidate.report is not None
        wanted = dict.fromkeys((*self._prefer, *policy.preferred_capabilities))
        return sum(
            1
            for capability in wanted
            if (evidence := candidate.report.capabilities.get(capability)) is not None
            and evidence.state is CapabilityState.SUPPORTED
        )

    async def resolve(self, request: ResolutionRequest, /) -> Backend:
        """Return the best satisfying candidate or explain every refusal."""
        if not isinstance(request, ResolutionRequest):
            raise TypeError("request must be a ResolutionRequest")
        policy, candidates = request.policy, request.candidates
        requirement = PolicyRequirement(policy, self._max_age)
        eligible = [candidate for candidate in candidates if not candidate.unsatisfied(requirement)]
        if not eligible:
            reasons = "; ".join(
                f"#{index} {_name(candidate)}: {', '.join(candidate.unsatisfied(requirement))}"
                for index, candidate in enumerate(candidates, 1)
            )
            raise SandboxCapabilityError(f"no backend satisfies the policy ({reasons})")
        best = max(eligible, key=lambda candidate: self._score(policy, candidate))
        return best.backend


def _name(candidate: Candidate) -> str:
    return (
        candidate.report.name if candidate.report is not None else type(candidate.backend).__name__
    )


async def _discover(backend: Backend) -> Candidate:
    try:
        report = await backend.discover()
    except Exception as error:
        detail = f"{type(error).__name__}: {error}"[:MAX_REASON]
        return Candidate(backend, None, detail)
    if not isinstance(report, BackendReport):
        return Candidate(backend, None, "discover() did not return a BackendReport")
    return Candidate(backend, report)


@dataclass(frozen=True, slots=True)
class BackendSelectionRequest:
    """The policy and constructed backends passed to :func:`select_backend`.

    Attributes:
        policy: The policy the chosen backend must enforce.
        backends: 1 to 64 distinct constructed candidate backends, in preference
            order; normalized to a tuple.
        resolver: Defaults to ``CapabilityResolver()``.
    """

    policy: SandboxPolicy
    backends: Sequence[Backend]
    resolver: BackendResolver | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.policy, SandboxPolicy):
            raise TypeError("policy must be a SandboxPolicy")
        if isinstance(self.backends, (str, bytes)) or not isinstance(self.backends, Sequence):
            raise TypeError("backends must be a sequence of Backend")
        backends = tuple(self.backends)
        if not backends or len(backends) > MAX_CANDIDATES:
            raise ValueError(f"backends must contain 1 to {MAX_CANDIDATES} candidates")
        if not all(isinstance(backend, Backend) for backend in backends):
            raise TypeError("backends must contain Backend instances")
        if len({id(backend) for backend in backends}) != len(backends):
            raise ValueError("backends must not repeat a backend instance")
        if self.resolver is not None and not isinstance(self.resolver, BackendResolver):
            raise TypeError("resolver must be a BackendResolver")
        object.__setattr__(self, "backends", backends)


async def select_backend(request: BackendSelectionRequest, /) -> Backend:
    """Discover every backend concurrently and let the resolver choose one.

    Returns:
        One of ``request.backends``; pass it to ``SandboxConfiguration(backend=...)``.
        Its ``prepare()`` still validates the full policy.

    Raises:
        SandboxCapabilityError: No candidate satisfies the policy.
        TypeError: ``request`` is not a :class:`BackendSelectionRequest`, or the
            resolver returned a backend that is not one of the candidates.
    """
    if not isinstance(request, BackendSelectionRequest):
        raise TypeError("request must be a BackendSelectionRequest")
    candidates_in = tuple(request.backends)
    resolver = request.resolver if request.resolver is not None else CapabilityResolver()
    async with asyncio.TaskGroup() as group:
        tasks = [group.create_task(_discover(backend)) for backend in candidates_in]
    candidates = tuple(task.result() for task in tasks)
    chosen = await resolver.resolve(ResolutionRequest(request.policy, candidates))
    if not any(chosen is backend for backend in candidates_in):
        raise TypeError("the resolver returned a backend that is not one of the candidates")
    return chosen
