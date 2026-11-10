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

__all__ = ["BackendResolver", "Candidate", "CapabilityResolver", "select_backend"]

MAX_CANDIDATES = 64
MAX_REASON = 300


@dataclass(frozen=True, slots=True)
class Candidate:
    """One backend and the discovery report it produced, or why discovery failed."""

    backend: Backend
    report: BackendReport | None
    error: str | None = None

    def unsatisfied(self, policy: SandboxPolicy) -> tuple[str, ...]:
        """Return why this candidate cannot satisfy ``policy``; empty when it can."""
        if self.report is None:
            return (f"discovery failed: {self.error}",)
        if not self.report.available:
            return (f"unavailable: {self.report.error or 'no reason reported'}",)
        reasons: list[str] = []
        for capability in policy.required_capabilities:
            evidence = self.report.capabilities.get(capability)
            if evidence is None:
                reasons.append(f"{capability.value} has no evidence")
            elif evidence.state is not CapabilityState.SUPPORTED:
                reasons.append(f"{capability.value} is {evidence.state.value}")
        return tuple(reasons)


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
            capabilities wins, and earlier candidates win equal counts.
    """

    def __init__(self, *, prefer: Sequence[Capability] = ()) -> None:
        if isinstance(prefer, (str, bytes)) or not all(
            isinstance(item, Capability) for item in prefer
        ):
            raise TypeError("prefer must be a sequence of Capability values")
        self._prefer = tuple(dict.fromkeys(prefer))

    def _score(self, candidate: Candidate) -> int:
        assert candidate.report is not None
        return sum(
            1
            for capability in self._prefer
            if (evidence := candidate.report.capabilities.get(capability)) is not None
            and evidence.state is CapabilityState.SUPPORTED
        )

    async def resolve(self, policy: SandboxPolicy, candidates: Sequence[Candidate]) -> Backend:
        """Return the best satisfying candidate or explain every refusal."""
        eligible = [candidate for candidate in candidates if not candidate.unsatisfied(policy)]
        if not eligible:
            reasons = "; ".join(
                f"#{index} {_name(candidate)}: {', '.join(candidate.unsatisfied(policy))}"
                for index, candidate in enumerate(candidates, 1)
            )
            raise SandboxCapabilityError(f"no backend satisfies the policy ({reasons})")
        best = max(eligible, key=self._score)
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
        One of ``backends``; pass it to ``Sandbox(backend=...)``. Its ``prepare()``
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
