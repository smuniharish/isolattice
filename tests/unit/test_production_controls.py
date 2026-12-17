"""Capability preferences, evidence freshness, quotas, health and artifact controls.

These are contract tests with test doubles: they prove the runtime's admission,
accounting and fail-closed wiring, not any backend's enforcement.
"""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import TYPE_CHECKING, override

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from isolattice import (
    DISABLEABLE_CAPABILITIES,
    ArtifactDeletionRequest,
    ArtifactExistenceRequest,
    ArtifactFetch,
    ArtifactKind,
    ArtifactListRequest,
    ArtifactManifest,
    ArtifactPublication,
    ArtifactSignature,
    BackendPreparationError,
    BackendReport,
    BackendSelectionRequest,
    CancellationRequest,
    Candidate,
    Capability,
    CapabilityEvidence,
    CapabilityResolver,
    CapabilityResolverConfiguration,
    CapabilityState,
    CheckpointRequest,
    CheckpointRestoreRequest,
    CommandRequest,
    CompatibilityRequest,
    ContainerSnapshotRequest,
    EventKind,
    EventSink,
    EvidenceFreshness,
    LocalArtifactStore,
    LocalArtifactStoreConfiguration,
    PluginLoadRequest,
    PolicyRequirement,
    QuotaConfiguration,
    QuotaResourceController,
    QuotaUsageRequest,
    ResolutionRequest,
    ResourceBudget,
    ResourceClaim,
    ResourceClaimRequest,
    ResourceController,
    ResourceUsage,
    RestoreEnvironmentRequest,
    Sandbox,
    SandboxArtifactError,
    SandboxCapabilityError,
    SandboxConfiguration,
    SandboxCreateRequest,
    SandboxPolicy,
    SandboxQuotaError,
    SandboxStateError,
    SnapshotRequest,
    TerminationPolicy,
    TerminationReport,
    TerminationVerificationError,
    policy_compatibility,
)
from isolattice.backend import PreparationRequest, ReconciliationRequest
from isolattice.backends.podman import _environment_conflicts
from tests.unit.test_async_runtime import FakeBackend, FakeSession
from tests.unit.test_async_runtime import request as make_request
from tests.unit.test_runtime_artifacts import (
    HmacArtifactSigner,
    HmacArtifactVerifier,
    RecordingSink,
    WorkspaceSession,
    owner,
    store,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from isolattice.backend import Boundary

_SUPPORTED = CapabilityEvidence(CapabilityState.SUPPORTED, "test double")
_MISSING = CapabilityEvidence(CapabilityState.UNSUPPORTED, "test double")


def report(
    supported: tuple[Capability, ...] = (),
    *,
    available: bool = True,
    observed_at: float | None = None,
) -> BackendReport:
    capabilities = {item: (_SUPPORTED if item in supported else _MISSING) for item in Capability}
    if observed_at is None:
        return BackendReport("fake", available, capabilities)
    return BackendReport("fake", available, capabilities, observed_at=observed_at)


class ReportingBackend(FakeBackend):
    def __init__(self, session: FakeSession, current: BackendReport) -> None:
        super().__init__(session)
        self.current = current
        self.prepared = 0

    @override
    async def discover(self) -> BackendReport:
        return self.current

    @override
    async def prepare(self, preparation: PreparationRequest, /) -> FakeSession:
        policy = preparation.policy
        sandbox_id = preparation.sandbox_id
        self.prepared += 1
        return await super().prepare(PreparationRequest(policy, sandbox_id))


class FreshSessionBackend(FakeBackend):
    """Prepares a new session per instance so instances close independently."""

    def __init__(self) -> None:
        super().__init__(FakeSession())
        self.fail_prepare = False

    @override
    async def prepare(self, preparation: PreparationRequest, /) -> FakeSession:
        if self.fail_prepare:
            raise RuntimeError("injected preparation failure")
        return FakeSession()


# Policy preferences


def test_policy_preferences_and_disabled_capabilities_are_validated() -> None:
    policy = SandboxPolicy(
        preferred_capabilities=(Capability.CHECKPOINTS,),
        disabled_capabilities=(Capability.SNAPSHOTS,),
    )
    assert policy.preferred_capabilities == (Capability.CHECKPOINTS,)
    assert policy.disabled_capabilities == (Capability.SNAPSHOTS,)
    assert (
        frozenset({Capability.SNAPSHOTS, Capability.CHECKPOINTS, Capability.PAUSE})
        == DISABLEABLE_CAPABILITIES
    )
    with pytest.raises(TypeError, match="sequence of Capability"):
        SandboxPolicy(preferred_capabilities="checkpoints")  # pyrefly: ignore[bad-argument-type]
    with pytest.raises(TypeError, match="contain Capability"):
        SandboxPolicy(preferred_capabilities=("checkpoints",))  # pyrefly: ignore[bad-argument-type]
    with pytest.raises(ValueError, match="repeat"):
        SandboxPolicy(preferred_capabilities=(Capability.PAUSE, Capability.PAUSE))
    with pytest.raises(ValueError, match="both required and preferred"):
        SandboxPolicy(
            required_capabilities=(Capability.VERIFIED_TERMINATION,),
            preferred_capabilities=(Capability.VERIFIED_TERMINATION,),
        )
    with pytest.raises(ValueError, match="only snapshots, checkpoints and pause"):
        SandboxPolicy(disabled_capabilities=(Capability.NETWORK_ISOLATION,))
    with pytest.raises(ValueError, match="disabled capability cannot also"):
        SandboxPolicy(
            preferred_capabilities=(Capability.PAUSE,),
            disabled_capabilities=(Capability.PAUSE,),
        )
    with pytest.raises(TypeError, match="accept_unmet_preferences"):
        SandboxPolicy(accept_unmet_preferences=1)  # pyrefly: ignore[bad-argument-type]


# Evidence freshness


def test_report_freshness_and_future_evidence() -> None:
    now = 1_000_000.0
    fresh = report(observed_at=now - 5)
    assert fresh.age(now=now) == pytest.approx(5)
    assert fresh.is_fresh(EvidenceFreshness(10, now=now))
    assert not fresh.is_fresh(EvidenceFreshness(1, now=now))
    assert not report(observed_at=now + 60).is_fresh(EvidenceFreshness(3600, now=now))
    assert report().is_fresh(EvidenceFreshness(60))
    with pytest.raises(ValueError, match="finite, nonnegative"):
        report(observed_at=float("nan"))
    with pytest.raises(TypeError, match="observed_at must be a number"):
        report(observed_at=True)


def test_policy_compatibility_explains_staleness_and_missing_evidence() -> None:
    policy = SandboxPolicy(required_capabilities=(Capability.CHECKPOINTS,))
    now = time.time()
    assert (
        policy_compatibility(
            CompatibilityRequest(PolicyRequirement(policy), report((Capability.CHECKPOINTS,)))
        )
        == ()
    )
    stale = report((Capability.CHECKPOINTS,), observed_at=now - 600)
    (reason,) = policy_compatibility(
        CompatibilityRequest(PolicyRequirement(policy, max_evidence_age=60, now=now), stale)
    )
    assert "600s old" in reason
    assert policy_compatibility(CompatibilityRequest(PolicyRequirement(policy), report())) == (
        "checkpoints is unsupported",
    )
    (unavailable,) = policy_compatibility(
        CompatibilityRequest(PolicyRequirement(policy), report(available=False))
    )
    assert unavailable.startswith("unavailable")
    preferred = SandboxPolicy(preferred_capabilities=(Capability.CHECKPOINTS,))
    assert policy_compatibility(CompatibilityRequest(PolicyRequirement(preferred), report())) == ()


def test_resolver_refuses_stale_evidence_and_scores_policy_preferences() -> None:
    plain, checkpointing, stale = (FakeBackend(FakeSession()) for _ in range(3))
    now = time.time()
    candidates = (
        Candidate(plain, report()),
        Candidate(checkpointing, report((Capability.CHECKPOINTS,))),
    )
    policy = SandboxPolicy(preferred_capabilities=(Capability.CHECKPOINTS,))

    async def check() -> None:
        assert (
            await CapabilityResolver().resolve(ResolutionRequest(SandboxPolicy(), candidates))
            is plain
        )
        assert (
            await CapabilityResolver().resolve(ResolutionRequest(policy, candidates))
            is checkpointing
        )
        old = (Candidate(stale, report(observed_at=now - 3600)),)
        with pytest.raises(SandboxCapabilityError, match="old"):
            await CapabilityResolver(CapabilityResolverConfiguration(max_evidence_age=60)).resolve(
                ResolutionRequest(SandboxPolicy(), old)
            )
        assert await CapabilityResolver().resolve(ResolutionRequest(SandboxPolicy(), old)) is stale

    asyncio.run(check())
    for invalid in (0, -1, float("inf"), True):
        with pytest.raises(ValueError, match="max_evidence_age"):
            CapabilityResolver(CapabilityResolverConfiguration(max_evidence_age=invalid))


def test_unmet_preferences_are_refused_unless_explicitly_accepted(tmp_path: Path) -> None:
    sink = RecordingSink()
    backend = ReportingBackend(FakeSession(), report())
    wanted = (Capability.CHECKPOINTS,)

    async def check() -> None:
        async with owner(backend, None, tmp_path, sink) as sandbox:
            with pytest.raises(SandboxCapabilityError, match="accept_unmet_preferences"):
                await sandbox.create(
                    SandboxCreateRequest(policy=SandboxPolicy(preferred_capabilities=wanted))
                )
            assert backend.prepared == 0
            accepted = SandboxPolicy(preferred_capabilities=wanted, accept_unmet_preferences=True)
            async with await sandbox.create(SandboxCreateRequest(policy=accepted)) as instance:
                assert instance.unmet_preferences == wanted
            backend.current = report(wanted)
            async with await sandbox.create(
                SandboxCreateRequest(policy=SandboxPolicy(preferred_capabilities=wanted))
            ) as instance:
                assert instance.unmet_preferences == ()

    asyncio.run(check())
    unmet = [event for event in sink.events if event.kind is EventKind.PREFERENCE_UNMET]
    assert len(unmet) == 1
    assert unmet[0].detail["capabilities"] == "checkpoints"
    assert unmet[0].is_warning


def test_unavailable_backend_leaves_every_preference_unmet(tmp_path: Path) -> None:
    backend = ReportingBackend(FakeSession(), report((Capability.PAUSE,), available=False))
    policy = SandboxPolicy(preferred_capabilities=(Capability.PAUSE,))

    async def check() -> None:
        async with owner(backend, None, tmp_path) as sandbox:
            with pytest.raises(SandboxCapabilityError, match="pause"):
                await sandbox.create(SandboxCreateRequest(policy=policy))

    asyncio.run(check())


# Quotas and admission


def test_resource_claim_from_policy_uses_worst_case_limits() -> None:
    per_execution = SandboxPolicy(
        memory_bytes=64 * 1024 * 1024,
        cpu_cores=0.5,
        process_limit=16,
        max_concurrent_executions=3,
    )
    claim = ResourceClaim.from_policy(ResourceClaimRequest("team-a", "id", per_execution))
    assert (claim.memory_bytes, claim.cpu_cores, claim.processes) == (
        3 * 64 * 1024 * 1024,
        1.5,
        48,
    )
    budgeted = SandboxPolicy(
        memory_bytes=64 * 1024 * 1024,
        max_concurrent_executions=3,
        instance_budget=ResourceBudget(memory_bytes=100 * 1024 * 1024),
    )
    assert (
        ResourceClaim.from_policy(ResourceClaimRequest("t", "id", budgeted)).memory_bytes
        == 100 * 1024 * 1024
    )
    unbounded = ResourceClaim.from_policy(ResourceClaimRequest("t", "id", SandboxPolicy()))
    assert (unbounded.memory_bytes, unbounded.cpu_cores, unbounded.processes) == (None,) * 3
    for tenant in ("", "-x", "a b", "x" * 129):
        with pytest.raises(ValueError, match="tenant"):
            ResourceClaim(tenant, "id", None, None, None)
    with pytest.raises(ValueError, match="positive integer"):
        ResourceClaim("t", "id", 0, None, None)
    with pytest.raises(ValueError, match="cpu_cores"):
        ResourceClaim("t", "id", None, float("nan"), None)


def test_quota_controller_counts_per_tenant_and_refuses_unbounded_claims() -> None:
    controller = QuotaResourceController(QuotaConfiguration(max_instances=2, max_memory_bytes=1000))

    async def check() -> None:
        first = ResourceClaim("a", "1", 600, None, None)
        await controller.acquire(first)
        with pytest.raises(ValueError, match="already holds"):
            await controller.acquire(first)
        with pytest.raises(SandboxQuotaError, match="memory_bytes 1000"):
            await controller.acquire(ResourceClaim("a", "2", 500, None, None))
        with pytest.raises(SandboxQuotaError, match="unbounded"):
            await controller.acquire(ResourceClaim("a", "3", None, None, None))
        await controller.acquire(ResourceClaim("b", "4", 900, None, None))
        assert controller.usage(QuotaUsageRequest("a")) == (1, 600, 0.0, 0)
        second = ResourceClaim("a", "5", 400, None, None)
        await controller.acquire(second)
        with pytest.raises(SandboxQuotaError, match="instances 2"):
            await controller.acquire(ResourceClaim("a", "6", 1, None, None))
        await controller.release(first)
        await controller.release(second)
        assert controller.usage(QuotaUsageRequest("a")) == (0, 0, 0.0, 0)
        with pytest.raises(ValueError, match="not acquired"):
            await controller.release(first)

    asyncio.run(check())
    with pytest.raises(ValueError, match="at least one quota"):
        QuotaConfiguration()
    with pytest.raises(ValueError, match="max_cpu_cores"):
        QuotaResourceController(QuotaConfiguration(max_cpu_cores=0))
    with pytest.raises(ValueError, match="max_instances"):
        QuotaResourceController(QuotaConfiguration(max_instances=True))


@settings(max_examples=60, deadline=None)
@given(
    st.lists(
        st.tuples(st.sampled_from(("a", "b")), st.integers(1, 400), st.booleans()),
        max_size=25,
    )
)
def test_quota_usage_never_exceeds_limits_and_returns_to_zero(
    steps: list[tuple[str, int, bool]],
) -> None:
    controller = QuotaResourceController(QuotaConfiguration(max_instances=3, max_memory_bytes=1000))

    async def check() -> None:
        held: list[ResourceClaim] = []
        for index, (tenant, memory, release) in enumerate(steps):
            if release and held:
                await controller.release(held.pop(0))
                continue
            claim = ResourceClaim(tenant, str(index), memory, None, None)
            try:
                await controller.acquire(claim)
            except SandboxQuotaError:
                continue
            held.append(claim)
            for name in ("a", "b"):
                instances, used, _, _ = controller.usage(QuotaUsageRequest(name))
                assert instances <= 3
                assert used <= 1000
        for claim in held:
            await controller.release(claim)
        assert (
            controller.usage(QuotaUsageRequest("a"))
            == controller.usage(QuotaUsageRequest("b"))
            == (0, 0, 0.0, 0)
        )

    asyncio.run(check())


class RecordingController(ResourceController):
    def __init__(self) -> None:
        self.acquired: list[ResourceClaim] = []
        self.released: list[ResourceClaim] = []
        self.refuse = False

    @override
    async def acquire(self, claim: ResourceClaim) -> None:
        if self.refuse:
            raise SandboxQuotaError("refused by test controller")
        self.acquired.append(claim)

    @override
    async def release(self, claim: ResourceClaim) -> None:
        self.released.append(claim)


def test_runtime_acquires_and_releases_claims_around_verified_cleanup(tmp_path: Path) -> None:
    controller = RecordingController()
    backend = FreshSessionBackend()
    policy = SandboxPolicy(memory_bytes=32 * 1024 * 1024, max_concurrent_executions=1)

    async def check() -> None:
        async with Sandbox(
            SandboxConfiguration(backend=backend, resource_controller=controller, tenant="team-a")
        ) as sandbox:
            async with await sandbox.create(SandboxCreateRequest(policy=policy)) as instance:
                (claim,) = controller.acquired
                assert claim.tenant == "team-a"
                assert claim.sandbox_id == instance.sandbox_id
                assert claim.memory_bytes == 32 * 1024 * 1024
                assert controller.released == []
            assert controller.released == [claim]
            controller.refuse = True
            with pytest.raises(SandboxQuotaError, match="refused"):
                await sandbox.create(SandboxCreateRequest(policy=policy))
            controller.refuse = False
            backend.fail_prepare = True
            with pytest.raises(RuntimeError, match="injected preparation"):
                await sandbox.create(SandboxCreateRequest(policy=policy))
            assert controller.released[-1] == controller.acquired[-1]
            assert len(controller.released) == 2

    asyncio.run(check())
    with pytest.raises(TypeError, match="ResourceController"):
        Sandbox(SandboxConfiguration(backend=backend, resource_controller=object()))  # pyrefly: ignore[bad-argument-type]
    with pytest.raises(ValueError, match="tenant"):
        Sandbox(SandboxConfiguration(backend=backend, tenant="bad tenant"))


def test_failed_cleanup_keeps_the_claim(tmp_path: Path) -> None:
    controller = RecordingController()
    session = WorkspaceSession(tmp_path)
    session.fail_close = True

    async def check() -> None:
        sandbox = Sandbox(
            SandboxConfiguration(backend=FakeBackend(session), resource_controller=controller)
        )
        instance = await sandbox.create(SandboxCreateRequest())
        with pytest.raises(BaseExceptionGroup, match="cleanup failed"):
            await instance.close()
        assert instance.state == "failed"
        assert controller.released == []
        session.fail_close = False
        await sandbox.close()
        assert controller.released == controller.acquired
        assert session.closed == 2

    asyncio.run(check())


def test_failed_claim_release_retains_ownership_for_retry() -> None:
    class FlakyController(RecordingController):
        def __init__(self) -> None:
            super().__init__()
            self.attempts = 0

        @override
        async def release(self, claim: ResourceClaim) -> None:
            self.attempts += 1
            if self.attempts == 1:
                raise RuntimeError("injected claim release failure")
            await super().release(claim)

    async def check() -> None:
        controller = FlakyController()
        sandbox = Sandbox(
            SandboxConfiguration(backend=FakeBackend(FakeSession()), resource_controller=controller)
        )
        instance = await sandbox.create(SandboxCreateRequest())
        with pytest.raises(BaseExceptionGroup, match="cleanup failed"):
            await instance.close()
        assert controller.released == []
        assert len(controller.acquired) == 1
        await instance.close()
        assert controller.attempts == 2
        assert controller.released == controller.acquired
        await sandbox.close()

    asyncio.run(check())


def test_slow_claim_release_is_bounded_and_not_started_twice() -> None:
    class GatedController(QuotaResourceController):
        def __init__(self) -> None:
            super().__init__(QuotaConfiguration(max_instances=1))
            self.started = asyncio.Event()
            self.release_gate = asyncio.Event()
            self.calls = 0

        @override
        async def release(self, claim: ResourceClaim) -> None:
            self.calls += 1
            self.started.set()
            await self.release_gate.wait()
            await super().release(claim)

    async def check() -> None:
        controller = GatedController()
        sandbox = Sandbox(
            SandboxConfiguration(backend=FakeBackend(FakeSession()), resource_controller=controller)
        )
        policy = SandboxPolicy(termination=TerminationPolicy(cleanup_deadline=0.1))
        instance = await sandbox.create(SandboxCreateRequest(policy=policy))
        closing = asyncio.create_task(instance.close())
        await controller.started.wait()
        try:
            with pytest.raises(BaseExceptionGroup) as failure:
                await asyncio.wait_for(asyncio.shield(closing), timeout=2)
            assert failure.group_contains(TerminationVerificationError, match="still running")
            assert controller.usage(QuotaUsageRequest("default"))[0] == 1
            assert controller.calls == 1
        finally:
            controller.release_gate.set()
            await asyncio.gather(closing, return_exceptions=True)
        await instance.close()
        assert controller.usage(QuotaUsageRequest("default"))[0] == 0
        assert controller.calls == 1
        await sandbox.close()

    asyncio.run(check())


def test_owner_keeps_a_slow_failed_admission_claim_release_owned() -> None:
    class GatedController(RecordingController):
        def __init__(self) -> None:
            super().__init__()
            self.started = asyncio.Event()
            self.gate = asyncio.Event()
            self.calls = 0

        @override
        async def release(self, claim: ResourceClaim) -> None:
            self.calls += 1
            if self.calls == 1:
                raise RuntimeError("injected first release failure")
            self.started.set()
            await self.gate.wait()
            await super().release(claim)

    async def check() -> None:
        controller = GatedController()
        backend = FreshSessionBackend()
        backend.fail_prepare = True
        policy = SandboxPolicy(termination=TerminationPolicy(cleanup_deadline=0.1))
        sandbox = Sandbox(
            SandboxConfiguration(backend=backend, resource_controller=controller, max_instances=1)
        )
        with pytest.raises(ExceptionGroup):
            await sandbox.create(SandboxCreateRequest(policy=policy))
        closing = asyncio.create_task(sandbox.close())
        await controller.started.wait()
        try:
            with pytest.raises(BaseExceptionGroup) as failure:
                await asyncio.wait_for(asyncio.shield(closing), timeout=2)
            assert failure.group_contains(TerminationVerificationError, match="still running")
            assert controller.released == []
            assert controller.calls == 2
        finally:
            controller.gate.set()
            await asyncio.gather(closing, return_exceptions=True)
        await sandbox.close()
        assert controller.released == controller.acquired
        assert controller.calls == 2

    asyncio.run(check())


def test_slow_claim_release_after_prepare_failure_does_not_block_create() -> None:
    class GatedController(RecordingController):
        def __init__(self) -> None:
            super().__init__()
            self.started = asyncio.Event()
            self.gate = asyncio.Event()

        @override
        async def release(self, claim: ResourceClaim) -> None:
            self.started.set()
            await self.gate.wait()
            await super().release(claim)

    async def check() -> None:
        controller = GatedController()
        backend = FreshSessionBackend()
        backend.fail_prepare = True
        policy = SandboxPolicy(termination=TerminationPolicy(cleanup_deadline=0.1))
        sandbox = Sandbox(
            SandboxConfiguration(backend=backend, resource_controller=controller, max_instances=1)
        )
        creating = asyncio.create_task(sandbox.create(SandboxCreateRequest(policy=policy)))
        await controller.started.wait()
        try:
            with pytest.raises(ExceptionGroup) as failure:
                await asyncio.wait_for(asyncio.shield(creating), timeout=2)
            assert failure.group_contains(RuntimeError, match="preparation failure")
            assert failure.group_contains(TerminationVerificationError, match="still running")
            assert controller.released == []
        finally:
            controller.gate.set()
            await asyncio.gather(creating, return_exceptions=True)
        await sandbox.close()
        assert controller.released == controller.acquired

    asyncio.run(check())


def test_uncertain_preparation_retains_quota_until_reconciled() -> None:
    class UncertainBackend(FakeBackend):
        reconciled = False

        @override
        async def prepare(self, preparation: PreparationRequest, /) -> FakeSession:
            raise TerminationVerificationError("injected uncertain preparation")

        @override
        async def reconcile(
            self, reconciliation: ReconciliationRequest, /
        ) -> tuple[TerminationReport, ...]:
            if not self.reconciled:
                raise TerminationVerificationError("injected uncertain reconciliation")
            return ()

    async def check() -> None:
        controller = RecordingController()
        backend = UncertainBackend(FakeSession())
        sandbox = Sandbox(
            SandboxConfiguration(backend=backend, resource_controller=controller, max_instances=1)
        )
        with pytest.raises(TerminationVerificationError, match="uncertain preparation"):
            await sandbox.create(SandboxCreateRequest())
        assert controller.released == []
        health = await sandbox.health()
        assert health.remaining_capacity == 0
        assert not health.healthy
        assert health.diagnostics.unreconciled_admissions == 1
        with pytest.raises(SandboxQuotaError):
            await sandbox.create(SandboxCreateRequest())
        with pytest.raises(BaseExceptionGroup, match="cleanup failed"):
            await sandbox.close()
        assert controller.released == []
        backend.reconciled = True
        await sandbox.close()
        assert controller.released == controller.acquired

    asyncio.run(check())


def test_failed_preparation_cleanup_retains_session_and_claim_for_retry() -> None:
    class FlakySession(FakeSession):
        closed = False

        @override
        async def close(self) -> None:
            if not self.closed:
                raise RuntimeError("injected cleanup failure")

    class FailedPreparation(FakeBackend):
        @override
        async def prepare(self, preparation: PreparationRequest, /) -> FakeSession:
            try:
                await self.session.close()
            except RuntimeError as cleanup:
                raise ExceptionGroup(
                    "preparation and cleanup failed",
                    [
                        RuntimeError("injected allocation failure"),
                        BackendPreparationError(self.session, cleanup),
                    ],
                ) from None
            raise AssertionError("initial cleanup should fail")

    async def check() -> None:
        controller = RecordingController()
        session = FlakySession()
        sandbox = Sandbox(
            SandboxConfiguration(
                backend=FailedPreparation(session), resource_controller=controller, max_instances=1
            )
        )
        with pytest.raises(ExceptionGroup) as failure:
            await sandbox.create(SandboxCreateRequest())
        assert failure.group_contains(RuntimeError, match="allocation failure")
        assert failure.group_contains(BackendPreparationError)
        assert controller.released == []
        health = await sandbox.health()
        assert health.remaining_capacity == 0
        assert len(health.diagnostics.instances) == 1
        with pytest.raises(BaseExceptionGroup, match="cleanup failed"):
            await sandbox.close()
        assert controller.released == []
        session.closed = True
        await sandbox.close()
        assert controller.released == controller.acquired

    asyncio.run(check())


def test_health_counts_an_inflight_admission_against_capacity() -> None:
    async def check() -> None:
        backend = FakeBackend(FakeSession())
        backend.prepare_gate = asyncio.Event()
        sandbox = Sandbox(SandboxConfiguration(backend=backend, max_instances=1))
        creating = asyncio.create_task(sandbox.create(SandboxCreateRequest()))
        try:
            await backend.preparing.wait()
            health = await sandbox.health()
            assert health.diagnostics.admitting == 1
            assert health.remaining_capacity == 0
            assert not health.accepting
        finally:
            backend.prepare_gate.set()
        await creating
        await sandbox.close()

    asyncio.run(check())


def test_max_instances_bounds_concurrent_admission_and_health(tmp_path: Path) -> None:
    backend = FreshSessionBackend()

    async def check() -> None:
        async with Sandbox(SandboxConfiguration(backend=backend, max_instances=2)) as sandbox:
            health = await sandbox.health()
            assert health.healthy
            assert health.accepting
            assert health.remaining_capacity == 2
            first, second = await asyncio.gather(
                sandbox.create(SandboxCreateRequest()), sandbox.create(SandboxCreateRequest())
            )
            with pytest.raises(SandboxQuotaError, match="maximum of 2"):
                await sandbox.create(SandboxCreateRequest())
            health = await sandbox.health()
            assert health.instances == 2
            assert health.remaining_capacity == 0
            assert not health.accepting
            await first.close()
            assert (await sandbox.health()).remaining_capacity == 1
            await second.close()

    asyncio.run(check())
    for invalid in (0, -1, True):
        with pytest.raises(ValueError, match="max_instances"):
            Sandbox(SandboxConfiguration(backend=backend, max_instances=invalid))


def test_concurrent_creates_never_exceed_max_instances() -> None:
    backend = FreshSessionBackend()

    async def check() -> None:
        async with Sandbox(SandboxConfiguration(backend=backend, max_instances=3)) as sandbox:
            results = await asyncio.gather(
                *(sandbox.create(SandboxCreateRequest()) for _ in range(10)), return_exceptions=True
            )
            created = [item for item in results if not isinstance(item, BaseException)]
            refused = [item for item in results if isinstance(item, SandboxQuotaError)]
            assert len(created) == 3
            assert len(refused) == 7
            for instance in created:
                await instance.close()

    asyncio.run(check())


def test_health_reports_discovery_failure_instead_of_raising() -> None:
    class Broken(FakeBackend):
        @override
        async def discover(self) -> BackendReport:
            raise OSError("engine socket is gone")

    async def check() -> None:
        async with Sandbox(SandboxConfiguration(backend=Broken(FakeSession()))) as sandbox:
            health = await sandbox.health()
            assert not health.backend_available
            assert health.report is None
            assert health.error is not None
            assert "engine socket is gone" in health.error
            assert not health.healthy
            assert health.remaining_capacity is None
            unavailable = ReportingBackend(FakeSession(), report(available=False))
        async with Sandbox(SandboxConfiguration(backend=unavailable)) as sandbox:
            assert not (await sandbox.health()).accepting

    asyncio.run(check())


# Execution lifecycle state and usage


class UsageSession(FakeSession):
    @override
    async def boundary_usage(self, boundary: Boundary) -> ResourceUsage:
        return ResourceUsage(memory_bytes=4096, cpu_seconds=0.25, processes=1)


def test_execution_state_started_and_usage() -> None:
    session = UsageSession()

    async def check() -> None:
        async with (
            Sandbox(SandboxConfiguration(backend=FakeBackend(session))) as sandbox,
            await sandbox.create(SandboxCreateRequest()) as instance,
        ):
            assert instance.state == "ready"
            gate = asyncio.Event()
            session.start_gate = gate
            handle = await instance.start(make_request("import time; time.sleep(30)"))
            await session.launching.wait()
            assert handle.state == "starting"
            assert handle.boundary_id == handle.execution_id
            with pytest.raises(SandboxStateError):
                await handle.usage()
            gate.set()
            await handle.started()
            assert handle.state == "running"
            usage = await handle.usage()
            assert (usage.memory_bytes, usage.processes) == (4096, 1)
            await handle.cancel(CancellationRequest(force=True))
            assert handle.state == "finished"
            with pytest.raises(SandboxStateError, match="running"):
                await handle.usage()

    asyncio.run(check())


def test_started_reports_an_execution_that_never_launched() -> None:
    session = FakeSession()
    session.fail_creation_unknown = True

    async def check() -> None:
        sandbox = Sandbox(SandboxConfiguration(backend=FakeBackend(session)))
        instance = await sandbox.create(SandboxCreateRequest())
        handle = await instance.start(make_request("pass"))
        with pytest.raises(SandboxStateError, match="ended before"):
            await handle.started()
        assert handle.boundary_id is None
        with pytest.raises(BaseException):  # noqa: B017, PT011 - the cleanup failure is reported
            await handle.wait()
        with pytest.raises(BaseExceptionGroup):
            await sandbox.close()

    asyncio.run(check())


def test_usage_needs_backend_support() -> None:
    session = FakeSession()

    async def check() -> None:
        async with (
            Sandbox(SandboxConfiguration(backend=FakeBackend(session))) as sandbox,
            await sandbox.create(SandboxCreateRequest()) as instance,
        ):
            handle = await instance.start(make_request("import time; time.sleep(30)"))
            await handle.started()
            with pytest.raises(SandboxCapabilityError, match="resource usage"):
                await handle.usage()
            await handle.cancel(CancellationRequest(force=True))

    asyncio.run(check())


def test_resource_usage_validates_readings() -> None:
    assert ResourceUsage().memory_bytes is None
    with pytest.raises(ValueError, match="memory_bytes"):
        ResourceUsage(memory_bytes=-1)
    with pytest.raises(ValueError, match="cpu_seconds"):
        ResourceUsage(cpu_seconds=float("inf"))


# Disabled facilities


def test_disabled_capabilities_refuse_artifacts_and_pause(tmp_path: Path) -> None:
    artifacts = store(tmp_path)
    session = WorkspaceSession(tmp_path / "root")
    (tmp_path / "root").mkdir()
    policy = SandboxPolicy(workspace=True, disabled_capabilities=tuple(DISABLEABLE_CAPABILITIES))

    async def check() -> None:
        async with (
            owner(FakeBackend(session), artifacts, tmp_path) as sandbox,
            await sandbox.create(SandboxCreateRequest(policy=policy)) as instance,
        ):
            with pytest.raises(SandboxCapabilityError, match="disables snapshots"):
                await instance.snapshot(SnapshotRequest("blocked"))
            with pytest.raises(SandboxCapabilityError, match="disables checkpoints"):
                await instance.restore(CheckpointRestoreRequest("blocked"))
            handle = await instance.start(make_request("import time; time.sleep(30)"))
            await handle.started()
            with pytest.raises(SandboxCapabilityError, match="disables checkpoints"):
                await handle.checkpoint(CheckpointRequest("blocked"))
            with pytest.raises(SandboxCapabilityError, match="disables pause"):
                await handle.pause()
            with pytest.raises(SandboxCapabilityError, match="disables snapshots"):
                await handle.snapshot_container(ContainerSnapshotRequest("blocked"))
            await handle.cancel(CancellationRequest(force=True))
            with pytest.raises(SandboxCapabilityError, match="disables snapshots"):
                await sandbox.create(
                    SandboxCreateRequest(policy=policy, workspace_snapshot="blocked")
                )
        assert await artifacts.list(ArtifactListRequest()) == ()

    asyncio.run(check())


# Moving checkpoints


def test_moving_checkpoint_stops_the_source_and_ends_it_cancelled(tmp_path: Path) -> None:
    artifacts = store(tmp_path)

    async def check() -> None:
        session = WorkspaceSession(tmp_path)
        async with (
            owner(FakeBackend(session), artifacts, tmp_path) as sandbox,
            await sandbox.create(SandboxCreateRequest()) as instance,
        ):
            handle = await instance.start(make_request("import time; time.sleep(30)"))
            await handle.started()
            with pytest.raises(TypeError, match="leave_running"):
                await handle.checkpoint(CheckpointRequest("bad", leave_running=1))  # pyrefly: ignore[bad-argument-type]
            manifest = await handle.checkpoint(CheckpointRequest("moved", leave_running=False))
            assert manifest.kind is ArtifactKind.EXECUTION_CHECKPOINT
            assert session.leave_running == [False]
            with pytest.raises(asyncio.CancelledError):
                await handle.wait()
            report = await handle.cancel(CancellationRequest())
            assert report is not None
            assert report.resources_released
            assert handle.state == "finished"
            restored = await instance.restore(CheckpointRestoreRequest("moved"))
            await session.restored_event.wait()
            await restored.cancel(CancellationRequest(force=True))

    asyncio.run(check())


# Artifact secrets


def test_artifacts_containing_configured_secrets_are_not_published(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    secret = "sk-test-0123456789"
    (root / "clean.txt").write_text("nothing to see")
    artifacts = store(tmp_path)
    staging = tmp_path / "staging"
    staging.mkdir()

    async def check() -> None:
        session = WorkspaceSession(root)
        async with (
            Sandbox(
                SandboxConfiguration(
                    backend=FakeBackend(session),
                    artifact_store=artifacts,
                    artifact_secrets=(secret,),
                    staging_directory=staging,
                )
            ) as sandbox,
            await sandbox.create(
                SandboxCreateRequest(policy=SandboxPolicy(workspace=True))
            ) as instance,
        ):
            await instance.snapshot(SnapshotRequest("clean"))
            (root / "leak.txt").write_text(f"token={secret}")
            with pytest.raises(SandboxArtifactError, match="configured secret"):
                await instance.snapshot(SnapshotRequest("leaky"))
        assert await artifacts.list(ArtifactListRequest()) == ("clean",)
        assert list(staging.iterdir()) == []

    asyncio.run(check())
    backend = FakeBackend(FakeSession())
    with pytest.raises(ValueError, match="4 to 4096"):
        Sandbox(SandboxConfiguration(backend=backend, artifact_secrets=("abc",)))
    with pytest.raises(TypeError, match="sequence"):
        Sandbox(SandboxConfiguration(backend=backend, artifact_secrets="secret-value"))
    with pytest.raises(ValueError, match="at most 64"):
        Sandbox(
            SandboxConfiguration(
                backend=backend, artifact_secrets=[f"secret-{n:04}" for n in range(65)]
            )
        )


def test_sandbox_configuration_is_immutable_and_hides_secrets(tmp_path: Path) -> None:
    backend = FakeBackend(FakeSession())
    secrets = ["secret-value", b"secret-value", "other-secret"]
    configuration = SandboxConfiguration(
        backend=backend, artifact_secrets=secrets, staging_directory=str(tmp_path)
    )
    secrets.append("late-secret")
    assert configuration.artifact_secrets == (b"secret-value", b"other-secret")
    assert "secret" not in repr(configuration)
    assert configuration.staging_directory == tmp_path
    assert configuration.policy_validators == ()
    with pytest.raises(TypeError):
        configuration.trusted_artifact_verifiers["k"] = None  # type: ignore[index]
    assert Sandbox(configuration).configuration is configuration
    with pytest.raises(TypeError, match="SandboxConfiguration"):
        Sandbox(backend)  # type: ignore[arg-type]


@settings(max_examples=60, deadline=None)
@given(st.integers(0, 3 * 1024 * 1024), st.binary(min_size=4, max_size=64))
def test_secret_scan_finds_secrets_across_chunk_boundaries(offset: int, secret: bytes) -> None:
    from isolattice.runtime import _contains_secret

    filler = b"\x00" * offset
    secret = secret.replace(b"\x00", b"\x01")
    import tempfile

    with tempfile.TemporaryDirectory() as directory:
        archive = Path(directory) / "archive"
        archive.write_bytes(filler + secret + b"\x00" * 7)
        assert _contains_secret(archive, (secret,))
        archive.write_bytes(filler)
        assert not _contains_secret(archive, (secret,))


# Manifest metadata and listing


def _manifest(**changes: object) -> ArtifactManifest:
    values: dict[str, object] = {
        "kind": ArtifactKind.EXECUTION_CHECKPOINT,
        "backend": "podman",
        "format": "backend-checkpoint",
        "archive": "run",
        "sha256": "0" * 64,
        "size": 1,
        "created_at": "2025-01-01T00:00:00+00:00",
    }
    values.update(changes)
    return ArtifactManifest(**values)  # pyrefly: ignore[bad-argument-type]


def test_manifest_metadata_round_trips_and_is_signed() -> None:
    plain = _manifest()
    assert "metadata" not in json.loads(plain.to_json())
    environment = {"podman.version": "5.4.0", "host.arch": "amd64"}
    recorded = _manifest(metadata=environment)
    assert list(recorded.metadata) == ["host.arch", "podman.version"]
    assert ArtifactManifest.from_json(recorded.to_json()) == recorded
    assert recorded.signing_payload() != plain.signing_payload()
    signed = _manifest(signature=ArtifactSignature("HMAC-SHA256-TEST", "k", b"sig"))
    assert ArtifactManifest.from_json(signed.to_json()).metadata == {}
    with pytest.raises(ValueError, match="key"):
        _manifest(metadata={"Bad Key": "x"})
    with pytest.raises(ValueError, match="value"):
        _manifest(metadata={"key": "x" * 300})
    with pytest.raises(ValueError, match="more than 32"):
        _manifest(metadata={f"k{n}": "v" for n in range(33)})
    record = json.loads(plain.to_json())
    record["metadata"] = {}
    with pytest.raises(ValueError, match="metadata"):
        ArtifactManifest.from_json(json.dumps(record).encode())


def test_checkpoint_environment_is_recorded_signed_and_checked(tmp_path: Path) -> None:
    artifacts = store(tmp_path)
    staging = tmp_path / "staging"
    staging.mkdir()
    signer = HmacArtifactSigner()
    verifier = HmacArtifactVerifier()

    class EnvironmentSession(WorkspaceSession):
        def __init__(self, root: Path, environment: dict[str, str]) -> None:
            super().__init__(root)
            self.environment = environment

        @override
        async def artifact_environment(self) -> Mapping[str, str]:
            return self.environment

        @override
        async def check_restore_environment(self, request: RestoreEnvironmentRequest, /) -> None:
            recorded = request.recorded
            if recorded != self.environment:
                raise SandboxArtifactError("incompatible test environment")

    async def check() -> None:
        session = EnvironmentSession(tmp_path, {"engine": "1"})
        async with (
            Sandbox(
                SandboxConfiguration(
                    backend=FakeBackend(session),
                    artifact_store=artifacts,
                    artifact_signer=signer,
                    trusted_artifact_verifiers={verifier.key_id: verifier},
                    require_signed_artifacts=True,
                    staging_directory=staging,
                )
            ) as sandbox,
            await sandbox.create(SandboxCreateRequest()) as instance,
        ):
            handle = await instance.start(make_request("import time; time.sleep(30)"))
            await handle.started()
            manifest = await handle.checkpoint(CheckpointRequest("env"))
            await handle.cancel(CancellationRequest(force=True))
            assert dict(manifest.metadata) == {"engine": "1"}
            session.environment = {"engine": "2"}
            with pytest.raises(SandboxArtifactError, match="incompatible"):
                await instance.restore(CheckpointRestoreRequest("env"))
            session.environment = {"engine": "1"}
            restored = await instance.restore(CheckpointRestoreRequest("env"))
            await restored.cancel(CancellationRequest(force=True))

    asyncio.run(check())


def test_podman_environment_conflicts() -> None:
    recorded = {
        "podman.version": "5.4.2",
        "host.arch": "amd64",
        "host.kernel": "6.6.87-microsoft-standard-WSL2",
        "oci.runtime": "crun",
        "oci.version": "crun version 1.21",
        "image.id": "sha256:abc",
    }
    assert _environment_conflicts(recorded, recorded) == []
    newer = {**recorded, "podman.version": "5.6.0", "host.kernel": "6.18.0", "oci.version": "1.28"}
    assert _environment_conflicts(recorded, newer) == []
    assert _environment_conflicts(recorded, {**recorded, "podman.version": "6.0.0"}) == [
        "Podman major version differs"
    ]
    older = {**recorded, "host.kernel": "6.1.0", "oci.version": "crun version 1.9"}
    assert _environment_conflicts(recorded, older) == [
        "kernel is older than the capturing kernel",
        "OCI runtime is older than the capturing runtime",
    ]
    assert _environment_conflicts(recorded, {**recorded, "image.id": "sha256:def"}) == [
        "image.id differs"
    ]
    missing = {key: value for key, value in recorded.items() if key != "host.kernel"}
    assert _environment_conflicts(recorded, missing) == ["host.kernel is missing or unparsable"]


def test_local_store_lists_only_published_artifacts(tmp_path: Path) -> None:
    root = tmp_path / "store"
    root.mkdir()
    artifacts = LocalArtifactStore(LocalArtifactStoreConfiguration(root))
    sink = RecordingSink()

    async def check() -> None:
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        (workspace / "file").write_text("x")
        session = WorkspaceSession(workspace)
        async with (
            owner(FakeBackend(session), artifacts, tmp_path, sink) as sandbox,
            await sandbox.create(
                SandboxCreateRequest(policy=SandboxPolicy(workspace=True))
            ) as instance,
        ):
            with pytest.raises(TypeError, match="SnapshotRequest"):
                await instance.snapshot("runs/a")  # pyrefly: ignore[bad-argument-type]
            for key in ("runs/a", "runs/b", "other"):
                await instance.snapshot(SnapshotRequest(key))
            (root / "runs" / "orphan").write_bytes(b"archive without manifest")
            (root / "runs" / ".hidden.manifest.json").write_bytes(b"{}")
            assert await sandbox.list_artifacts(ArtifactListRequest()) == (
                "other",
                "runs/a",
                "runs/b",
            )
            assert await sandbox.list_artifacts(ArtifactListRequest("runs/")) == (
                "runs/a",
                "runs/b",
            )
            assert await sandbox.delete_artifact(ArtifactDeletionRequest("runs/a"))
            assert not await sandbox.delete_artifact(ArtifactDeletionRequest("runs/a"))
            assert await sandbox.list_artifacts(ArtifactListRequest("runs/")) == ("runs/b",)
            with pytest.raises(TypeError, match="prefix"):
                await sandbox.list_artifacts(ArtifactListRequest(1))  # pyrefly: ignore[bad-argument-type]
            with pytest.raises(TypeError, match="ArtifactListRequest"):
                await sandbox.list_artifacts("runs/")  # pyrefly: ignore[bad-argument-type]
            with pytest.raises(TypeError, match="ArtifactDeletionRequest"):
                await sandbox.delete_artifact("runs/b")  # pyrefly: ignore[bad-argument-type]
            assert await sandbox.list_artifacts(ArtifactListRequest("runs/")) == ("runs/b",)
        async with Sandbox(
            SandboxConfiguration(backend=FakeBackend(FakeSession()))
        ) as unconfigured:
            with pytest.raises(SandboxCapabilityError):
                await unconfigured.list_artifacts(ArtifactListRequest())

    asyncio.run(check())
    deleted = [event for event in sink.events if event.kind is EventKind.ARTIFACT_DELETED]
    assert [event.detail["key"] for event in deleted] == ["runs/a"]


def test_artifact_store_listing_defaults_to_unsupported() -> None:
    from isolattice import ArtifactStore

    class Minimal(ArtifactStore):
        async def publish(self, publication: ArtifactPublication, /) -> None:
            raise NotImplementedError

        async def fetch(self, retrieval: ArtifactFetch, /) -> ArtifactManifest:
            raise NotImplementedError

        async def exists(self, request: ArtifactExistenceRequest, /) -> bool:
            return False

        async def delete(self, request: ArtifactDeletionRequest, /) -> bool:
            return False

    with pytest.raises(SandboxCapabilityError, match="cannot list"):
        asyncio.run(Minimal().list(ArtifactListRequest()))


@pytest.mark.parametrize(
    ("build", "error"),
    [
        (lambda: CommandRequest("podman"), TypeError),
        (lambda: CommandRequest(()), ValueError),
        (lambda: CommandRequest(("pod\0man",)), ValueError),
        (lambda: CommandRequest(("podman",), stdin=1), TypeError),  # pyrefly: ignore[bad-argument-type]
        (lambda: ResolutionRequest(SandboxPolicy(), ("backend",)), TypeError),  # pyrefly: ignore[bad-argument-type]
        (lambda: BackendSelectionRequest(SandboxPolicy(), ()), ValueError),
        (lambda: EvidenceFreshness(-1.0), ValueError),
        (lambda: EvidenceFreshness(1.0, now=float("nan")), TypeError),
        (lambda: QuotaConfiguration(), ValueError),
        (lambda: ResourceClaimRequest("", "sandbox", SandboxPolicy()), ValueError),
        (lambda: PluginLoadRequest("a.b:C", base=EventSink, trusted="a.b:C"), TypeError),
        (lambda: PluginLoadRequest("no-colon", base=EventSink, trusted={"no-colon"}), ValueError),
    ],
)
def test_single_object_requests_reject_invalid_input(
    build: Callable[[], object], error: type[Exception]
) -> None:
    with pytest.raises(error):
        build()


def test_single_object_requests_normalize_mutable_input() -> None:
    argv = ["podman", "info"]
    command = CommandRequest(argv)
    argv.append("--debug")
    assert command.argv == ("podman", "info")
    trusted = ["a.b:C"]
    plugin = PluginLoadRequest("a.b:C", base=EventSink, trusted=trusted)
    trusted.append("x.y:Z")
    assert plugin.trusted == frozenset({"a.b:C"})


def test_backend_configurations_freeze_mutable_input() -> None:
    from isolattice import KubernetesBackendConfiguration, LinuxNamespaceBackendConfiguration

    selector = {"zone": "a", "arch": "amd64"}
    kubernetes = KubernetesBackendConfiguration(
        kubeconfig="config", context="ctx", namespace="ns", image="img", node_selector=selector
    )
    selector["zone"] = "b"
    assert dict(kubernetes.node_selector) == {"arch": "amd64", "zone": "a"}
    with pytest.raises(TypeError):
        kubernetes.node_selector["zone"] = "c"  # pyrefly: ignore[unsupported-operation]
    paths = ["/usr", "/etc"]
    linux = LinuxNamespaceBackendConfiguration(
        cgroup_root="/sys/fs/cgroup/x", read_only_paths=paths
    )
    paths.append("/tmp")
    assert linux.read_only_paths == ("/usr", "/etc")


@pytest.mark.parametrize(
    "backend",
    [
        "DockerBackend",
        "PodmanBackend",
        "KubernetesBackend",
        "LinuxNamespaceBackend",
        "MacOSSeatbeltBackend",
        "WindowsJobBackend",
        "WindowsAppContainerBackend",
    ],
)
def test_backends_require_their_configuration_model(backend: str) -> None:
    import isolattice

    with pytest.raises(TypeError, match="configuration must be"):
        getattr(isolattice, backend)(object())
