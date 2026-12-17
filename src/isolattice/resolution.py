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

from .backend import Backend
from .contracts import ExtensionPoint
from .errors import SandboxCapabilityError
from .models import BackendReport, Capability, CapabilityState, SandboxPolicy

__all__ = [
    "BackendResolver",
    "Candidate",
    "CapabilityResolver",
    "policy_compatibility",
    "select_backend",
]

MAX_CANDIDATES = 64
MAX_REASON = 300


def policy_compatibility(
    policy: SandboxPolicy,
    report: BackendReport,
    *,
    max_evidence_age: float | None = None,
    now: float | None = None,
) -> tuple[str, ...]:
    """Explain why ``report`` cannot satisfy ``policy``; empty when it can.

    Only required capabilities are checked; preferences never make a backend
    incompatible. With ``max_evidence_age``, evidence older than that many seconds
    (or stamped in the future) is refused as stale.
    """
    if not isinstance(policy, SandboxPolicy):
        raise TypeError("policy must be a SandboxPolicy")
    if not isinstance(report, BackendReport):
        raise TypeError("report must be a BackendReport")
    if not report.available:
        return (f"unavailable: {report.error or 'no reason reported'}",)
    reasons: list[str] = []
    if max_evidence_age is not None and not report.is_fresh(max_evidence_age, now=now):
        reasons.append(
            f"evidence is {report.age(now=now):.0f}s old, beyond the {max_evidence_age}s limit"
        )
    for capability in policy.required_capabilities:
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

    def unsatisfied(
        self, policy: SandboxPolicy, *, max_evidence_age: float | None = None
    ) -> tuple[str, ...]:
        """Return why this candidate cannot satisfy ``policy``; empty when it can."""
        if self.report is None:
            return (f"discovery failed: {self.error}",)
        return policy_compatibility(policy, self.report, max_evidence_age=max_evidence_age)


class BackendResolver(ExtensionPoint):
    """Choose a backend for a policy from discovered candidates.

    Implementations receive every candidate with its report, in the caller's
    order, and must return one of the given backends or raise
    ``SandboxCapabilityError``. They must not construct new backends.
    """

    @abstractmethod
    async def resolve(self, policy: SandboxPolicy, candidates: Sequence[Candidate]) -> Backend:
        """Return the backend to use, or raise ``SandboxCapabilityError``."""


class CapabilityResolver(BackendResolver):
    """Select the first available candidate that supports every required capability.

    Args:
        prefer: Capabilities that are not required but break ties: among the
            candidates satisfying the policy, the one supporting the most preferred
            capabilities wins, and earlier candidates win equal counts. The policy's
            own ``preferred_capabilities`` are added to this list.
        max_evidence_age: Refuse candidates whose discovery evidence is older than
            this many seconds.
    """

    def __init__(
        self, *, prefer: Sequence[Capability] = (), max_evidence_age: float | None = None
    ) -> None:
        if isinstance(prefer, (str, bytes)) or not all(
            isinstance(item, Capability) for item in prefer
        ):
            raise TypeError("prefer must be a sequence of Capability values")
        if max_evidence_age is not None and (
            isinstance(max_evidence_age, bool)
            or not isinstance(max_evidence_age, (int, float))
            or not max_evidence_age > 0
            or max_evidence_age == float("inf")
        ):
            raise ValueError("max_evidence_age must be a positive, finite number of seconds")
        self._prefer = tuple(dict.fromkeys(prefer))
        self._max_age = max_evidence_age

    def _score(self, policy: SandboxPolicy, candidate: Candidate) -> int:
        assert candidate.report is not None
        wanted = dict.fromkeys((*self._prefer, *policy.preferred_capabilities))
        return sum(
            1
            for capability in wanted
            if (evidence := candidate.report.capabilities.get(capability)) is not None
            and evidence.state is CapabilityState.SUPPORTED
        )

    async def resolve(self, policy: SandboxPolicy, candidates: Sequence[Candidate]) -> Backend:
        """Return the best satisfying candidate or explain every refusal."""
        age = self._max_age
        eligible = [
            candidate
            for candidate in candidates
            if not candidate.unsatisfied(policy, max_evidence_age=age)
        ]
        if not eligible:
            reasons = "; ".join(
                f"#{index} {_name(candidate)}: "
                f"{', '.join(candidate.unsatisfied(policy, max_evidence_age=age))}"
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


async def select_backend(
    policy: SandboxPolicy,
    backends: Sequence[Backend],
    *,
    resolver: BackendResolver | None = None,
) -> Backend:
    """Discover every backend concurrently and let ``resolver`` choose one.

    Args:
        policy: The policy the chosen backend must enforce.
        backends: Constructed candidate backends, in preference order.
        resolver: Defaults to ``CapabilityResolver()``.

    Returns:
        One of ``backends``; pass it to ``SandboxConfiguration(backend=...)``. Its ``prepare()``
        still validates the full policy.

    Raises:
        SandboxCapabilityError: No candidate satisfies the policy.
        TypeError: The arguments are invalid, or the resolver returned a backend
            that is not one of the candidates.
    """
    if not isinstance(policy, SandboxPolicy):
        raise TypeError("policy must be a SandboxPolicy")
    if isinstance(backends, (str, bytes)) or not isinstance(backends, Sequence):
        raise TypeError("backends must be a sequence of Backend")
    candidates_in = tuple(backends)
    if not candidates_in or len(candidates_in) > MAX_CANDIDATES:
        raise ValueError(f"backends must contain 1 to {MAX_CANDIDATES} candidates")
    if not all(isinstance(backend, Backend) for backend in candidates_in):
        raise TypeError("backends must contain Backend instances")
    if len({id(backend) for backend in candidates_in}) != len(candidates_in):
        raise ValueError("backends must not repeat a backend instance")
    chosen_resolver = resolver if resolver is not None else CapabilityResolver()
    if not isinstance(chosen_resolver, BackendResolver):
        raise TypeError("resolver must be a BackendResolver")
    async with asyncio.TaskGroup() as group:
        tasks = [group.create_task(_discover(backend)) for backend in candidates_in]
    candidates = tuple(task.result() for task in tasks)
    chosen = await chosen_resolver.resolve(policy, candidates)
    if not any(chosen is backend for backend in candidates_in):
        raise TypeError("the resolver returned a backend that is not one of the candidates")
    return chosen
