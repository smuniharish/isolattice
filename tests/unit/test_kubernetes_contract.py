"""Platform-independent contract tests for the Kubernetes adapter."""

import asyncio
import copy
import dataclasses
import json
from collections.abc import Callable
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from hypothesis import given
from hypothesis import strategies as st

from isolattice import (
    Capability,
    CapabilityState,
    EgressRule,
    ExecutionRequest,
    KubernetesBackend,
    KubernetesBackendConfiguration,
    NetworkAccess,
    ResourceBudget,
    SandboxBackendError,
    SandboxCapabilityError,
    SandboxPolicy,
    TerminationReport,
    TerminationSignalRequest,
    TerminationVerificationError,
    TransportProtocol,
)
from isolattice.backend import (
    Boundary,
    BoundaryTerminationRequest,
    PreparationRequest,
    ReconciliationRequest,
    RecoverablePreparationRequest,
    RecoverableReconciliationRequest,
    RecoveryBoundary,
    RecoveryContext,
    RecoveryResource,
    RecoveryState,
)
from isolattice.backends import _bootstrap, kubernetes
from isolattice.backends import _kubernetes_network as network
from isolattice.backends._cli import CommandError
from isolattice.termination import BoundaryState, Observation

SANDBOX = "b" * 32
EXECUTION = "c" * 32
POD_UID = "0f0e0d0c-0b0a-4908-8706-050403020100"
NAME = f"isolattice-{EXECUTION}"


def cluster() -> kubernetes._Cluster:
    return kubernetes._Cluster(
        executable="kubectl",
        kubeconfig="kubeconfig",
        context="kind-test",
        namespace="isolattice-test",
        image="alpine:3.22",
        command_timeout=5,
        startup_timeout=30,
        server="v1.37.0",
    )


def backend() -> KubernetesBackend:
    return KubernetesBackend(
        KubernetesBackendConfiguration(
            kubeconfig="kubeconfig",
            context="kind-test",
            namespace="isolattice-test",
            image="alpine",
        )
    )


def enabled(**kwargs: Any) -> SandboxPolicy:
    return SandboxPolicy(
        network=NetworkAccess.ENABLED,
        **kwargs,
    )


def test_unavailable_report_supports_nothing() -> None:
    report = kubernetes._report(False, "unreachable")
    assert not report.available
    assert report.error == "unreachable"
    assert set(report.capabilities) == set(Capability)
    assert {evidence.state for evidence in report.capabilities.values()} == {
        CapabilityState.UNSUPPORTED
    }


def test_available_report_never_claims_network_isolation_or_unimplemented_features() -> None:
    report = kubernetes._report(True, cluster=cluster())
    states = {name: evidence.state for name, evidence in report.capabilities.items()}
    for capability in (
        Capability.NETWORK_ISOLATION,
        Capability.PROCESS_LIMIT,
        Capability.SNAPSHOTS,
        Capability.CHECKPOINTS,
        Capability.INSTANCE_LIMITS,
        Capability.WORKSPACE,
    ):
        assert states[capability] is CapabilityState.UNSUPPORTED
    for capability in (
        Capability.FILESYSTEM_ISOLATION,
        Capability.PROCESS_ISOLATION,
        Capability.VERIFIED_TERMINATION,
        Capability.ENVIRONMENT_ISOLATION,
        Capability.DISK_LIMIT,
    ):
        assert states[capability] is CapabilityState.LIMITED
    assert report.limitations[0].startswith("Pods share the node kernel")
    assert report.limitations[-1] == "Kubernetes API v1.37.0; namespace isolattice-test."


def network_plan() -> network.NetworkPlan:
    return network.NetworkPlan(
        NetworkAccess.ALLOWLIST,
        (
            EgressRule("1.1.1.1/32", ports=(443,)),
            EgressRule("2001:db8::/32", protocol=TransportProtocol.UDP),
        ),
        "alpine:3.22",
        20,
    )


def test_network_capabilities_require_probe_configuration() -> None:
    report = kubernetes._report(True, cluster=cluster(), network_probe=True)
    assert report.capabilities[Capability.NETWORK_ISOLATION].state is CapabilityState.LIMITED
    assert report.capabilities[Capability.NETWORK_ALLOWLIST].state is CapabilityState.SUPPORTED
    unavailable = kubernetes._report(False, "offline", network_probe=True)
    assert all(
        evidence.state is CapabilityState.UNSUPPORTED
        for evidence in unavailable.capabilities.values()
    )


def test_network_manifest_has_protocol_ports_and_uid_owner() -> None:
    plan = network_plan()
    selector = {kubernetes._EXECUTION_LABEL: EXECUTION}
    policy = plan.policy(
        name=NAME,
        namespace="isolattice-test",
        labels=selector,
        selector=selector,
        owner_uid=POD_UID,
    )
    metadata = policy["metadata"]
    assert isinstance(metadata, dict)
    assert metadata["ownerReferences"] == [
        {"apiVersion": "v1", "kind": "Pod", "name": NAME, "uid": POD_UID}
    ]
    assert policy["spec"] == {
        "podSelector": {"matchLabels": selector},
        "policyTypes": ["Ingress", "Egress"],
        "egress": [
            {
                "to": [{"ipBlock": {"cidr": "1.1.1.1/32"}}],
                "ports": [{"protocol": "TCP", "port": 443}],
            },
            {"to": [{"ipBlock": {"cidr": "2001:db8::/32"}}], "ports": [{"protocol": "UDP"}]},
        ],
    }
    plan.validate_policy(policy, selector)
    probe = plan.probe_container(65534)
    plan.validate_probe(probe, 65534)
    assert probe["imagePullPolicy"] == "Never"
    script = plan.probe_command()[-1]
    assert script.index(network.REACHABLE) < script.index(network.ENFORCED)
    assert 'while [ "$denied" -lt 3 ]' in script
    assert "exit 125" in script


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("podSelector", {}),
        ("policyTypes", ["Egress"]),
        ("ingress", [{}]),
        ("egress", [{}]),
    ],
)
def test_network_policy_admission_cannot_weaken_restrictions(field: str, value: object) -> None:
    plan = network_plan()
    selector = {"execution": EXECUTION}
    spec = plan.policy_spec(selector)
    spec[field] = value
    with pytest.raises(SandboxCapabilityError, match="changed"):
        plan.validate_policy({"spec": spec}, selector)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("image", "other"),
        ("command", ["/bin/true"]),
        ("env", [{"name": "KUBERNETES_SERVICE_HOST", "value": "attacker"}]),
        ("volumeMounts", [{"name": "secret", "mountPath": "/etc"}]),
        ("securityContext", {"privileged": True}),
        ("restartPolicy", "Always"),
    ],
)
def test_network_probe_admission_mutations_are_rejected(field: str, value: object) -> None:
    plan = network_plan()
    probe = plan.probe_container(65534)
    probe[field] = value
    with pytest.raises(SandboxCapabilityError, match="changed"):
        plan.validate_probe(probe, 65534)


@pytest.mark.parametrize(
    ("selector", "matches"),
    [
        ({}, True),
        (None, True),
        ({"matchLabels": {"owner": "mine"}}, True),
        ({"matchLabels": {"owner": "other"}}, False),
        ({"matchExpressions": [{"key": "owner", "operator": "In", "values": ["mine"]}]}, True),
        ({"matchExpressions": [{"key": "owner", "operator": "NotIn", "values": ["mine"]}]}, False),
        ({"matchExpressions": [{"key": "absent", "operator": "NotIn", "values": ["x"]}]}, True),
        ({"matchExpressions": [{"key": "owner", "operator": "Exists"}]}, True),
        ({"matchExpressions": [{"key": "owner", "operator": "DoesNotExist"}]}, False),
        ({"matchExpressions": [{"key": "absent", "operator": "DoesNotExist"}]}, True),
        ({"matchExpressions": [{"key": "owner", "operator": "Unknown"}]}, True),
        ({"matchExpressions": ["malformed"]}, True),
    ],
)
def test_network_selectors_fail_closed(selector: object, matches: bool) -> None:
    assert network.selector_matches(selector, {"owner": "mine"}) is matches


def test_foreign_network_policy_is_rejected_before_waiting_for_denial(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plan = network_plan()
    current = kubernetes._KubernetesSession(
        cluster(), kubernetes._Limits.from_policy(enabled()), 3, plan
    )
    calls: list[str] = []

    async def probe(
        self: kubernetes._KubernetesSession, boundary: Boundary
    ) -> tuple[int | None, str]:
        calls.append("probe")
        return None, network.REACHABLE

    async def invoke(
        config: kubernetes._Cluster, operation: str, *args: str, **kwargs: object
    ) -> tuple[bytes, bytes, int]:
        calls.append(operation)
        if operation == "NetworkPolicy creation":
            policy = plan.policy(
                name=NAME,
                namespace=config.namespace,
                labels={},
                selector={kubernetes._EXECUTION_LABEL: EXECUTION},
                owner_uid=POD_UID,
            )
            _set(("metadata", "uid"), "6f0e0d0c-0b0a-4908-8706-050403020100")(policy)
            return json.dumps(policy).encode(), b"", 0
        assert operation == "NetworkPolicy listing"
        return (
            json.dumps(
                {
                    "items": [
                        {"metadata": {"uid": "6f0e0d0c-0b0a-4908-8706-050403020100"}},
                        {
                            "metadata": {"uid": "foreign", "name": "allow"},
                            "spec": {"podSelector": {}},
                        },
                    ]
                }
            ).encode(),
            b"",
            0,
        )

    monkeypatch.setattr(kubernetes._KubernetesSession, "_probe_state", probe)
    monkeypatch.setattr(kubernetes, "_invoke", invoke)
    with pytest.raises(SandboxCapabilityError, match="additive"):
        asyncio.run(current._enforce_network(BOUNDARY, plan))
    assert calls == ["probe", "NetworkPolicy creation", "NetworkPolicy listing"]


@pytest.mark.parametrize(
    "states",
    [
        [(125, "")],
        [(None, network.REACHABLE), (125, network.REACHABLE)],
        [(None, network.REACHABLE), (0, network.REACHABLE)],
    ],
)
def test_failed_network_probe_never_releases_workload(
    states: list[tuple[int | None, str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    plan = network_plan()
    current = kubernetes._KubernetesSession(
        cluster(), kubernetes._Limits.from_policy(enabled()), 3, plan
    )
    observations = iter(states)

    async def probe(
        self: kubernetes._KubernetesSession, boundary: Boundary
    ) -> tuple[int | None, str]:
        return next(observations)

    async def invoke(
        config: kubernetes._Cluster,
        operation: str,
        *args: str,
        stdin: bytes | None = None,
        **kwargs: object,
    ) -> tuple[bytes, bytes, int]:
        assert stdin is not None
        policy = json.loads(stdin)
        policy["metadata"]["uid"] = "6f0e0d0c-0b0a-4908-8706-050403020100"
        return json.dumps(policy).encode(), b"", 0

    async def reject(
        self: kubernetes._KubernetesSession, policy_uid: str, labels: dict[str, str]
    ) -> None:
        return None

    monkeypatch.setattr(kubernetes._KubernetesSession, "_probe_state", probe)
    monkeypatch.setattr(kubernetes._KubernetesSession, "_reject_additive_policies", reject)
    monkeypatch.setattr(kubernetes, "_invoke", invoke)
    with pytest.raises(SandboxCapabilityError, match="network probe"):
        asyncio.run(current._enforce_network(BOUNDARY, plan))


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("namespace", "other"),
        ("name", "other"),
        ("ownerReferences", [{"apiVersion": "v1", "kind": "Secret", "name": NAME, "uid": POD_UID}]),
        ("ownerReferences", []),
        ("uid", None),
    ],
)
def test_network_policy_ownership_mutation_fails_before_workload_release(
    field: str, value: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    plan = network_plan()
    current = kubernetes._KubernetesSession(
        cluster(), kubernetes._Limits.from_policy(enabled()), 3, plan
    )

    async def probe(
        self: kubernetes._KubernetesSession, boundary: Boundary
    ) -> tuple[int | None, str]:
        return None, network.REACHABLE

    async def invoke(
        config: kubernetes._Cluster,
        operation: str,
        *args: str,
        stdin: bytes | None = None,
        **kwargs: object,
    ) -> tuple[bytes, bytes, int]:
        assert operation == "NetworkPolicy creation"
        assert stdin is not None
        policy = json.loads(stdin)
        policy["metadata"]["uid"] = "6f0e0d0c-0b0a-4908-8706-050403020100"
        policy["metadata"][field] = value
        return json.dumps(policy).encode(), b"", 0

    monkeypatch.setattr(kubernetes._KubernetesSession, "_probe_state", probe)
    monkeypatch.setattr(kubernetes, "_invoke", invoke)
    expected_error = TerminationVerificationError if field == "uid" else SandboxCapabilityError
    with pytest.raises(expected_error):
        asyncio.run(current._enforce_network(BOUNDARY, plan))


def test_uncertain_network_policy_creation_retains_intent_and_refuses_cleanup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorded: list[RecoveryResource] = []
    operations: list[str] = []

    async def record(resource: RecoveryResource) -> None:
        recorded.append(resource)

    async def probe(
        self: kubernetes._KubernetesSession, boundary: Boundary
    ) -> tuple[int | None, str]:
        return None, network.REACHABLE

    async def invoke(
        _: kubernetes._Cluster, operation: str, *args: str, **kwargs: object
    ) -> tuple[bytes, bytes, int]:
        operations.append(operation)
        raise CommandError("injected late create", possibly_accepted=True)

    monkeypatch.setattr(kubernetes._KubernetesSession, "_probe_state", probe)
    monkeypatch.setattr(kubernetes, "_invoke", invoke)
    plan = network_plan()
    current = kubernetes._KubernetesSession(
        cluster(),
        kubernetes._Limits(),
        3,
        plan,
        RecoveryContext("ab" * 32, record),
    )

    async def check() -> None:
        with pytest.raises(TerminationVerificationError, match="original identity"):
            await current._enforce_network(BOUNDARY, plan)
        assert recorded == [RecoveryResource("networkpolicy-intent", NAME, owner_id=POD_UID)]
        with pytest.raises(TerminationVerificationError, match="remains uncertain"):
            await current._release_network(BOUNDARY)
        assert operations == ["NetworkPolicy creation"]

    asyncio.run(check())


def test_network_probe_manifest_is_validated_with_the_pod() -> None:
    current = kubernetes._KubernetesSession(
        cluster(),
        kubernetes._Limits.from_policy(enabled(memory_bytes=2**26, cpu_cores=0.25)),
        3,
        network_plan(),
    )
    pod = admitted(current, REQUEST)
    current._validate(BOUNDARY, pod, REQUEST)
    _set(("metadata", "labels", "admission-label"), "foreign-policy-target")(pod)
    with pytest.raises(SandboxCapabilityError, match="labels"):
        current._validate(BOUNDARY, pod, REQUEST)


@pytest.mark.parametrize("value", [None, [], [{"name": "other"}]])
def test_missing_or_changed_network_init_container_fails_closed(value: object) -> None:
    current = kubernetes._KubernetesSession(
        cluster(),
        kubernetes._Limits.from_policy(enabled(memory_bytes=2**26, cpu_cores=0.25)),
        3,
        network_plan(),
    )
    pod = admitted(current, REQUEST)
    _set(("spec", "initContainers"), value)(pod)
    with pytest.raises(SandboxCapabilityError, match="network probe"):
        current._validate(BOUNDARY, pod, REQUEST)


def test_network_policy_release_uses_original_uid(monkeypatch: pytest.MonkeyPatch) -> None:
    current = session()
    current._network_requested.add(POD_UID)
    current._network_uids[POD_UID] = "policy-uid"
    existing = True
    calls: list[str] = []

    async def invoke(
        config: kubernetes._Cluster,
        operation: str,
        *args: str,
        stdin: bytes | None = None,
        **kwargs: object,
    ) -> tuple[bytes, bytes, int]:
        nonlocal existing
        calls.append(operation)
        if operation == "NetworkPolicy deletion":
            assert stdin is not None
            assert json.loads(stdin)["preconditions"] == {"uid": "policy-uid"}
            assert (
                f"--raw=/apis/networking.k8s.io/v1/namespaces/{config.namespace}/networkpolicies/{NAME}"
                in args
            )
            existing = False
            return b"{}", b"", 0
        assert operation == "NetworkPolicy reconciliation"
        policy = network_plan().policy(
            name=NAME,
            namespace=config.namespace,
            labels={kubernetes._OWNER_LABEL: SANDBOX, kubernetes._EXECUTION_LABEL: EXECUTION},
            selector={},
            owner_uid=POD_UID,
        )
        _set(("metadata", "uid"), "policy-uid")(policy)
        return json.dumps(policy).encode() if existing else b"", b"", 0

    monkeypatch.setattr(kubernetes, "_invoke", invoke)
    asyncio.run(current._release_network(BOUNDARY))
    assert calls == [
        "NetworkPolicy reconciliation",
        "NetworkPolicy deletion",
        "NetworkPolicy reconciliation",
    ]
    assert not current._network_requested
    assert not current._network_uids


@pytest.mark.parametrize("known", [True, False])
def test_network_policy_cleanup_never_deletes_a_foreign_policy(
    known: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    current = session()
    current._network_requested.add(POD_UID)
    if known:
        current._network_uids[POD_UID] = "original-policy-uid"

    async def invoke(
        config: kubernetes._Cluster, operation: str, *args: str, **kwargs: object
    ) -> tuple[bytes, bytes, int]:
        assert operation == "NetworkPolicy reconciliation"
        return json.dumps({"metadata": {"uid": "replacement", "labels": {}}}).encode(), b"", 0

    monkeypatch.setattr(kubernetes, "_invoke", invoke)
    with pytest.raises(SandboxBackendError, match="original UID"):
        asyncio.run(current._release_network(BOUNDARY))
    assert POD_UID in current._network_requested


@pytest.mark.parametrize(
    ("text", "value"),
    [
        ("64Mi", Decimal(64 * 2**20)),
        ("250m", Decimal("0.25")),
        ("1", Decimal(1)),
        ("1.5", Decimal("1.5")),
        ("8k", Decimal(8000)),
        ("2Gi", Decimal(2 * 2**30)),
    ],
)
def test_quantities_parse_exactly(text: str, value: Decimal) -> None:
    assert kubernetes._quantity(text) == value


@pytest.mark.parametrize("text", [None, 5, "", "1e3", "-1", "1 Mi", "Mi", "1.Mi", "1mi"])
def test_noncanonical_quantities_are_rejected(text: object) -> None:
    assert kubernetes._quantity(text) is None


@given(st.integers(min_value=0, max_value=2**62))
def test_byte_quantities_round_trip(value: int) -> None:
    assert kubernetes._quantity(str(value)) == value
    if value % 2**20 == 0:
        assert kubernetes._quantity(f"{value // 2**20}Mi") == value


@given(st.integers(min_value=10, max_value=10**6))
def test_millicpu_budgets_round_trip(millicpu: int) -> None:
    cores = float(Decimal(millicpu) / 1000)
    limits = kubernetes._Limits.from_policy(enabled(cpu_cores=cores))
    assert limits.millicpu == millicpu
    assert limits.resources()["cpu"] == f"{millicpu}m"
    assert limits.checks(await_start=True).cpu_quota == millicpu * 100


@given(st.floats(min_value=1e-9, max_value=0.0099, allow_nan=False))
def test_tiny_cpu_budgets_are_rejected(cores: float) -> None:
    with pytest.raises(SandboxCapabilityError):
        kubernetes._Limits.from_policy(enabled(cpu_cores=cores))


@pytest.mark.parametrize("cores", [0.0105, 1.0001])
def test_fractional_millicores_are_rejected(cores: float) -> None:
    with pytest.raises(SandboxCapabilityError):
        kubernetes._Limits.from_policy(enabled(cpu_cores=cores))


@given(st.integers(min_value=1, max_value=2**40))
def test_scratch_must_be_page_aligned(scratch: int) -> None:
    policy = enabled(scratch_bytes=scratch)
    if scratch % 4096:
        with pytest.raises(SandboxCapabilityError):
            kubernetes._Limits.from_policy(policy)
    else:
        limits = kubernetes._Limits.from_policy(policy)
        assert limits.checks(await_start=False).scratch_kib == scratch // 1024


def test_small_memory_budgets_are_rejected() -> None:
    with pytest.raises(SandboxCapabilityError):
        kubernetes._Limits.from_policy(enabled(memory_bytes=6 * 2**20 - 1))


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("kubeconfig", ""),
        ("context", "-x"),
        ("namespace", "Upper"),
        ("namespace", "a" * 64),
        ("image", "bad\0image"),
    ],
)
def test_constructor_requires_explicit_values(field: str, value: str) -> None:
    arguments = {
        "kubeconfig": "kubeconfig",
        "context": "ctx",
        "namespace": "isolattice-test",
        "image": "alpine",
        field: value,
    }
    with pytest.raises(ValueError, match=f"^{field} must be "):
        KubernetesBackend(
            KubernetesBackendConfiguration(
                kubeconfig=arguments["kubeconfig"],
                context=arguments["context"],
                namespace=arguments["namespace"],
                image=arguments["image"],
            )
        )


def test_kubectl_always_receives_explicit_configuration() -> None:
    assert cluster().command("get", "pods") == (
        "kubectl",
        "--kubeconfig=kubeconfig",
        "--context=kind-test",
        "--namespace=isolattice-test",
        "get",
        "pods",
    )


@pytest.mark.parametrize(
    "policy",
    [
        SandboxPolicy(),
        enabled(read_only_root=False),
        enabled(workspace=True),
        enabled(instance_budget=ResourceBudget(memory_bytes=2**26)),
        enabled(process_limit=16),
        enabled(memory_bytes=1024),
        enabled(scratch_bytes=1000),
        enabled(scratch_bytes=4096, scratch_inodes=64),
        enabled(required_capabilities=(Capability.MEMORY_LIMIT,)),
        enabled(workspace=True, workspace_bytes=1 << 20),
    ],
)
def test_unsupported_policies_are_rejected_before_contacting_the_cluster(
    policy: SandboxPolicy, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def forbidden(self: KubernetesBackend) -> kubernetes._Cluster:
        raise AssertionError("the cluster must not be contacted")

    monkeypatch.setattr(KubernetesBackend, "_probe", forbidden)
    with pytest.raises(SandboxCapabilityError):
        asyncio.run(backend().prepare(PreparationRequest(policy, SANDBOX)))


@pytest.mark.parametrize(
    "capability",
    [Capability.NETWORK_ISOLATION, Capability.FILESYSTEM_ISOLATION, Capability.DISK_LIMIT],
)
def test_required_limited_capabilities_fail_closed(
    capability: Capability, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def probe(self: KubernetesBackend) -> kubernetes._Cluster:
        return cluster()

    monkeypatch.setattr(KubernetesBackend, "_probe", probe)
    policy = enabled(required_capabilities=(capability,), scratch_bytes=4096)
    with pytest.raises(SandboxCapabilityError):
        asyncio.run(backend().prepare(PreparationRequest(policy, SANDBOX)))


def test_required_memory_and_cpu_are_accepted_with_budgets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def probe(self: KubernetesBackend) -> kubernetes._Cluster:
        return cluster()

    monkeypatch.setattr(KubernetesBackend, "_probe", probe)
    policy = enabled(
        memory_bytes=2**26,
        cpu_cores=0.25,
        required_capabilities=(Capability.MEMORY_LIMIT, Capability.CPU_LIMIT),
    )
    session = asyncio.run(backend().prepare(PreparationRequest(policy, SANDBOX)))
    assert session.backend_name == "kubernetes"


def test_prelude_checks_scratch_mount_and_gates_on_start() -> None:
    script = _bootstrap.KernelChecks(uid=65534, gid=65534, scratch_kib=8192, await_start=True)
    text = script.script()
    assert "/proc/self/mounts" in text
    assert ",rw,*,size=8192k,*" in text
    gate = text.index('IFS= read -r start && [ "$start" = "$1" ]')
    assert gate < text.index('exec "$@"')
    plain = _bootstrap.KernelChecks(uid=65534, gid=65534).script()
    assert "read -r start" not in plain
    assert "/proc/self/mounts" not in plain


def session(**kwargs: object) -> kubernetes._KubernetesSession:
    limits = kubernetes._Limits.from_policy(enabled(**kwargs))
    return kubernetes._KubernetesSession(cluster(), limits, 3)


def admitted(
    current: kubernetes._KubernetesSession, request: ExecutionRequest
) -> dict[str, object]:
    """Simulate API-server defaulting on the requested manifest."""
    pod = json.loads(json.dumps(current._manifest(request, NAME, SANDBOX, EXECUTION)))
    pod["metadata"]["uid"] = POD_UID
    pod["spec"]["dnsPolicy"] = "ClusterFirst"
    pod["spec"]["serviceAccountName"] = "default"
    container = pod["spec"]["containers"][0]
    container["terminationMessagePath"] = "/dev/termination-log"
    container["resources"]["limits"]["memory"] = "64Mi"
    container["resources"]["requests"]["cpu"] = "250m"
    if "volumes" in pod["spec"]:
        pod["spec"]["volumes"][0]["emptyDir"]["sizeLimit"] = "8Mi"
    return dict(pod)


REQUEST = ExecutionRequest(("/bin/echo", "hi"), environment={"GREETING": "hi"}, timeout=5)
BOUNDARY = Boundary(POD_UID, NAME, SANDBOX, EXECUTION)


def limited_session() -> kubernetes._KubernetesSession:
    return session(memory_bytes=2**26, cpu_cores=0.25, scratch_bytes=8 * 2**20)


def test_manifest_requests_every_control() -> None:
    current = limited_session()
    pod = current._manifest(REQUEST, NAME, SANDBOX, EXECUTION)
    spec = pod["spec"]
    assert isinstance(spec, dict)
    assert spec["restartPolicy"] == "Never"
    assert spec["automountServiceAccountToken"] is False
    assert spec["enableServiceLinks"] is False
    assert spec["activeDeadlineSeconds"] == 5 + 30 + 3
    container = spec["containers"][0]
    assert container["imagePullPolicy"] == "Never"
    assert container["securityContext"]["capabilities"] == {"drop": ["ALL"]}
    assert container["resources"]["limits"] == container["resources"]["requests"]
    assert container["command"][:2] == ["/bin/sh", "-c"]


def test_admitted_pod_with_server_defaults_is_accepted() -> None:
    current = limited_session()
    current._validate(BOUNDARY, admitted(current, REQUEST), REQUEST)


def _set(path: tuple[object, ...], value: object) -> Callable[[dict[str, object]], None]:
    def mutate(data: dict[str, object]) -> None:
        target: Any = data
        for key in path[:-1]:
            target = target[key]
        target[path[-1]] = value

    return mutate


C = ("spec", "containers", 0)
TAMPERING = {
    "name": _set(("metadata", "name"), "other"),
    "namespace": _set(("metadata", "namespace"), "default"),
    "owner": _set(("metadata", "labels", kubernetes._OWNER_LABEL), "x"),
    "restart": _set(("spec", "restartPolicy"), "Always"),
    "token": _set(("spec", "automountServiceAccountToken"), True),
    "service account": _set(("spec", "serviceAccountName"), "builder"),
    "links": _set(("spec", "enableServiceLinks"), True),
    "host network": _set(("spec", "hostNetwork"), True),
    "host pid": _set(("spec", "hostPID"), True),
    "shared pid": _set(("spec", "shareProcessNamespace"), True),
    "runtime class": _set(("spec", "runtimeClassName"), "unconfined"),
    "grace": _set(("spec", "terminationGracePeriodSeconds"), 30),
    "deadline": _set(("spec", "activeDeadlineSeconds"), None),
    "init": _set(("spec", "initContainers"), [{"name": "x"}]),
    "root": _set(("spec", "securityContext", "runAsUser"), 0),
    "nonroot": _set(("spec", "securityContext", "runAsNonRoot"), False),
    "sysctls": _set(("spec", "securityContext", "sysctls"), [{"name": "a", "value": "1"}]),
    "seccomp": _set(("spec", "securityContext", "seccompProfile"), {"type": "Unconfined"}),
    "volume": _set(("spec", "volumes"), [{"name": "scratch", "hostPath": {"path": "/"}}]),
    "disk scratch": _set(("spec", "volumes", 0, "emptyDir", "medium"), ""),
    "scratch size": _set(("spec", "volumes", 0, "emptyDir", "sizeLimit"), "16Mi"),
    "extra container": lambda pod: pod["spec"]["containers"].append({}),
    "escalation": _set((*C, "securityContext", "allowPrivilegeEscalation"), True),
    "privileged": _set((*C, "securityContext", "privileged"), True),
    "writable root": _set((*C, "securityContext", "readOnlyRootFilesystem"), False),
    "caps kept": _set((*C, "securityContext", "capabilities"), {"drop": []}),
    "caps added": _set((*C, "securityContext", "capabilities", "add"), ["SYS_ADMIN"]),
    "unmasked proc": _set((*C, "securityContext", "procMount"), "Unmasked"),
    "container root": _set((*C, "securityContext", "runAsUser"), 0),
    "image": _set((*C, "image"), "evil"),
    "pull": _set((*C, "imagePullPolicy"), "Always"),
    "command": _set((*C, "command"), ["/bin/sh", "-c", "id"]),
    "args": _set((*C, "args"), ["x"]),
    "cwd": _set((*C, "workingDir"), "/etc"),
    "env": _set((*C, "env"), [{"name": "HTTP_PROXY", "value": "x"}]),
    "env from": _set((*C, "envFrom"), [{"secretRef": {"name": "s"}}]),
    "tty": _set((*C, "tty"), True),
    "stdin once": _set((*C, "stdinOnce"), False),
    "mount": _set((*C, "volumeMounts"), [{"name": "scratch", "mountPath": "/"}]),
    "lifecycle": _set((*C, "lifecycle"), {"postStart": {}}),
    "memory": _set((*C, "resources", "limits", "memory"), "128Mi"),
    "cpu": _set((*C, "resources", "requests", "cpu"), "500m"),
    "no limits": _set((*C, "resources"), {}),
}


@pytest.mark.parametrize("mutation", TAMPERING.values(), ids=TAMPERING.keys())
def test_weakened_admission_is_rejected(mutation: Callable[[dict[str, object]], None]) -> None:
    current = limited_session()
    pod = copy.deepcopy(admitted(current, REQUEST))
    mutation(pod)
    with pytest.raises((SandboxCapabilityError, SandboxBackendError)):
        current._validate(BOUNDARY, pod, REQUEST)


def placed_session() -> kubernetes._KubernetesSession:
    placed = dataclasses.replace(
        cluster(),
        service_account="sandbox-runner",
        node_selector=(("isolattice.io/pool", "sandbox"), ("kubernetes.io/os", "linux")),
    )
    return kubernetes._KubernetesSession(placed, kubernetes._Limits(), 3)


def test_service_account_and_node_selector_are_requested_and_verified() -> None:
    current = placed_session()
    pod = admitted(current, REQUEST)
    spec = pod["spec"]
    assert isinstance(spec, dict)
    assert spec["automountServiceAccountToken"] is False
    assert spec["nodeSelector"] == {"isolattice.io/pool": "sandbox", "kubernetes.io/os": "linux"}
    spec["serviceAccountName"] = "sandbox-runner"
    spec["nodeSelector"]["topology.kubernetes.io/zone"] = "a"
    current._validate(BOUNDARY, pod, REQUEST)
    for mutate in (
        _set(("spec", "serviceAccountName"), "default"),
        _set(("spec", "nodeSelector"), {"kubernetes.io/os": "linux"}),
        _set(("spec", "nodeSelector", "isolattice.io/pool"), "other"),
    ):
        changed = copy.deepcopy(pod)
        mutate(changed)
        with pytest.raises((SandboxCapabilityError, SandboxBackendError)):
            current._validate(BOUNDARY, changed, REQUEST)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"service_account": "Bad_Name"},
        {"service_account": ""},
        {"node_selector": {"bad key!": "x"}},
        {"node_selector": {"pool": "-bad"}},
        {"node_selector": {"Example.COM/pool": "x"}},
        {"node_selector": {"pool": "x" * 64}},
    ],
)
def test_invalid_placement_configuration_is_rejected(kwargs: dict[str, Any]) -> None:
    with pytest.raises(ValueError, match=r"service_account|node_selector"):
        KubernetesBackend(
            KubernetesBackendConfiguration(
                kubeconfig="kubeconfig",
                context="kind-test",
                namespace="ns",
                image="alpine",
                **kwargs,
            )
        )


def test_node_selector_must_be_a_mapping() -> None:
    with pytest.raises(TypeError):
        KubernetesBackend(
            KubernetesBackendConfiguration(
                kubeconfig="k",
                context="c",
                namespace="ns",
                image="alpine",
                node_selector=[("pool", "x")],  # pyrefly: ignore[bad-argument-type]
            )
        )


def test_unlimited_pod_must_have_no_volumes() -> None:
    current = session()
    pod = admitted(current, REQUEST)
    current._validate(BOUNDARY, pod, REQUEST)
    _set(("spec", "volumes"), [{"name": "x", "emptyDir": {}}])(pod)
    with pytest.raises(SandboxCapabilityError):
        current._validate(BOUNDARY, pod, REQUEST)


def pod_with(state: object, *, uid: str = POD_UID, labels: object = None) -> bytes:
    return json.dumps(
        {
            "metadata": {
                "uid": uid,
                "namespace": "isolattice-test",
                "labels": labels
                if labels is not None
                else {kubernetes._OWNER_LABEL: SANDBOX, kubernetes._EXECUTION_LABEL: EXECUTION},
            },
            "status": {"containerStatuses": state},
        }
    ).encode()


def observe(stdout: bytes, monkeypatch: pytest.MonkeyPatch) -> Observation:
    async def invoke(*args: object, **kwargs: object) -> tuple[bytes, bytes, int]:
        return stdout, b"", 0

    monkeypatch.setattr(kubernetes, "_invoke", invoke)
    driver = kubernetes._KubernetesDriver(cluster(), session(), BOUNDARY)
    return asyncio.run(driver.observe())


@pytest.mark.parametrize(
    ("stdout", "state", "code"),
    [
        (b"", BoundaryState.ABSENT, None),
        (pod_with(None), BoundaryState.CREATED, None),
        (pod_with([{"name": "workload", "state": {"waiting": {}}}]), BoundaryState.CREATED, None),
        (pod_with([{"name": "workload", "state": {"running": {}}}]), BoundaryState.RUNNING, None),
        (
            pod_with([{"name": "workload", "state": {"terminated": {"exitCode": 7}}}]),
            BoundaryState.EXITED,
            7,
        ),
        (
            pod_with([{"name": "workload", "state": {"terminated": {"exitCode": "7"}}}]),
            BoundaryState.UNKNOWN,
            None,
        ),
        (
            pod_with([{"name": "workload", "state": {}}, {"name": "workload", "state": {}}]),
            BoundaryState.UNKNOWN,
            None,
        ),
        (pod_with([{"name": "workload", "state": {"other": {}}}]), BoundaryState.UNKNOWN, None),
    ],
)
def test_driver_maps_container_states(
    stdout: bytes, state: BoundaryState, code: int | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    observation = observe(stdout, monkeypatch)
    assert observation.state is state
    assert observation.exit_code == code


def test_driver_refuses_pods_without_ownership_labels(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(SandboxBackendError):
        observe(pod_with([], labels={kubernetes._OWNER_LABEL: "other"}), monkeypatch)


def test_kubernetes_driver_releases_on_stop() -> None:
    assert kubernetes._KubernetesDriver.signal_releases is True


@pytest.mark.parametrize(
    ("returncode", "stderr", "accepted"),
    [
        (0, b"", True),
        (1, b'Error from server (NotFound): pods "x" not found', True),
        (1, b"Error from server (Conflict): precondition failed", True),
        (1, b"Error from server (Forbidden): denied", False),
        (1, b"connection refused", False),
    ],
)
def test_deletion_is_uid_preconditioned(
    returncode: int, stderr: bytes, accepted: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[tuple[object, ...], dict[str, object]]] = []

    async def invoke(*args: object, **kwargs: object) -> tuple[bytes, bytes, int]:
        calls.append((args, kwargs))
        return b"", stderr, returncode

    monkeypatch.setattr(kubernetes, "_invoke", invoke)
    driver = kubernetes._KubernetesDriver(cluster(), session(), BOUNDARY)
    if accepted:
        asyncio.run(driver.signal(TerminationSignalRequest(force=True)))
    else:
        with pytest.raises(SandboxBackendError):
            asyncio.run(driver.signal(TerminationSignalRequest(force=True)))
    args, kwargs = calls[0]
    assert f"--raw=/api/v1/namespaces/isolattice-test/pods/{NAME}" in args
    body = json.loads(kwargs["stdin"])  # pyrefly: ignore[bad-argument-type]
    assert body["preconditions"] == {"uid": POD_UID}
    assert body["gracePeriodSeconds"] == 1


def owned_listing(*pods: tuple[str, str, str]) -> bytes:
    return json.dumps(
        {
            "items": [
                {
                    "metadata": {
                        "uid": uid,
                        "name": name,
                        "labels": {
                            kubernetes._OWNER_LABEL: SANDBOX,
                            kubernetes._EXECUTION_LABEL: execution,
                        },
                    }
                }
                for uid, name, execution in pods
            ]
        }
    ).encode()


def test_recovery_refuses_all_pods_if_one_is_unrecorded(monkeypatch: pytest.MonkeyPatch) -> None:
    other = "d" * 32
    namespace_uid = "5f0e0d0c-0b0a-4908-8706-050403020100"
    listing = owned_listing(
        (POD_UID, NAME, EXECUTION),
        ("1f0e0d0c-0b0a-4908-8706-050403020100", "renamed", other),
    )
    selectors: list[str] = []
    terminated: list[Boundary] = []

    async def probe(self: KubernetesBackend) -> kubernetes._Cluster:
        return dataclasses.replace(cluster(), namespace_uid=namespace_uid)

    async def invoke(
        _: object, operation: str, *args: str, **kwargs: object
    ) -> tuple[bytes, bytes, int]:
        assert operation == "owned Pod recovery listing"
        selectors.extend(arg for arg in args if arg.startswith("--selector="))
        return listing, b"", 0

    async def terminate(self: object, request: BoundaryTerminationRequest, /) -> TerminationReport:
        boundary = request.boundary
        terminated.append(boundary)
        return TerminationReport(boundary.boundary_id, 1, 2, "terminated", True)

    monkeypatch.setattr(KubernetesBackend, "_probe", probe)
    monkeypatch.setattr(kubernetes, "_invoke", invoke)
    monkeypatch.setattr(kubernetes._KubernetesSession, "terminate", terminate)
    target = backend()
    recovery = RecoveryState(
        f"{type(target).__module__}:{type(target).__qualname__}",
        "ab" * 32,
        True,
        (RecoveryResource("namespace", "isolattice-test", namespace_uid),),
        (RecoveryBoundary(EXECUTION, "pod", NAME, POD_UID),),
    )
    with pytest.raises(TerminationVerificationError, match="unrecorded"):
        asyncio.run(
            target.reconcile_recoverable(
                RecoverableReconciliationRequest(SANDBOX, SandboxPolicy().termination, recovery)
            )
        )
    assert selectors == [f"--selector={kubernetes._OWNER_LABEL}={SANDBOX}"]
    assert terminated == []


def test_reconcile_without_durable_evidence_never_contacts_the_cluster(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def probe(self: KubernetesBackend) -> kubernetes._Cluster:
        raise AssertionError("unverified reconciliation must not contact the cluster")

    monkeypatch.setattr(KubernetesBackend, "_probe", probe)
    with pytest.raises(SandboxCapabilityError, match="cannot reconcile"):
        asyncio.run(
            backend().reconcile(ReconciliationRequest(SANDBOX, SandboxPolicy().termination))
        )
    with pytest.raises(ValueError, match="sandbox_id"):
        asyncio.run(
            backend().reconcile_recoverable(
                RecoverableReconciliationRequest("not-a-sandbox", SandboxPolicy().termination, None)
            )
        )


JOB_POD_UID = "2f0e0d0c-0b0a-4908-8706-050403020100"
JOB_POD = f"{NAME}-x7k2p"


def job_cluster() -> kubernetes._Cluster:
    return dataclasses.replace(cluster(), jobs=True)


def job_session(**kwargs: object) -> kubernetes._KubernetesSession:
    limits = kubernetes._Limits.from_policy(enabled(**kwargs))
    return kubernetes._KubernetesSession(job_cluster(), limits, 3)


def admitted_job(current: kubernetes._KubernetesSession) -> dict[str, Any]:
    job = json.loads(json.dumps(current._manifest(REQUEST, NAME, SANDBOX, EXECUTION)))
    job["metadata"]["uid"] = POD_UID
    job["spec"]["completionMode"] = "NonIndexed"
    job["spec"]["suspend"] = False
    job["spec"]["selector"] = {"matchLabels": {kubernetes._JOB_UID_LABEL: POD_UID}}
    return job


def job_pod(
    *,
    uid: str = JOB_POD_UID,
    name: str = JOB_POD,
    owner: object = None,
    state: object = None,
) -> dict[str, Any]:
    return {
        "metadata": {
            "name": name,
            "uid": uid,
            "namespace": "isolattice-test",
            "labels": {
                kubernetes._OWNER_LABEL: SANDBOX,
                kubernetes._EXECUTION_LABEL: EXECUTION,
                kubernetes._JOB_UID_LABEL: POD_UID,
                kubernetes._UNPREFIXED_JOB_UID_LABEL: POD_UID,
                kubernetes._JOB_NAME_LABEL: NAME,
                kubernetes._UNPREFIXED_JOB_NAME_LABEL: NAME,
            },
            "ownerReferences": owner
            if owner is not None
            else [
                {
                    "apiVersion": "batch/v1",
                    "kind": "Job",
                    "name": NAME,
                    "uid": POD_UID,
                    "controller": True,
                }
            ],
        },
        "status": {"containerStatuses": state},
    }


def test_workload_must_be_pod_or_job() -> None:
    with pytest.raises(ValueError, match="workload"):
        KubernetesBackend(
            KubernetesBackendConfiguration(
                kubeconfig="kubeconfig",
                context="kind-test",
                namespace="isolattice-test",
                image="alpine",
                workload="deployment",  # pyrefly: ignore[bad-argument-type]
            )
        )


@pytest.mark.parametrize(("version", "available"), [("v1.26.9", False), ("v1.27.0", True)])
def test_job_mode_requires_job_identity_labels(
    version: str, available: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def invoke(
        _: object, operation: str, *args: str, **kwargs: object
    ) -> tuple[bytes, bytes, int]:
        if operation == "server discovery":
            return json.dumps({"serverVersion": {"gitVersion": version}}).encode(), b"", 0
        body = {"metadata": {"name": "isolattice-test"}, "status": {"phase": "Active"}}
        return json.dumps(body).encode(), b"", 0

    monkeypatch.setattr(kubernetes, "_invoke", invoke)
    jobs = KubernetesBackend(
        KubernetesBackendConfiguration(
            kubeconfig="kubeconfig",
            context="kind-test",
            namespace="isolattice-test",
            image="alpine",
            executable="kubectl",
            workload="job",
        )
    )
    report = asyncio.run(jobs.discover())
    assert report.available is available
    if available:
        detail = report.capabilities[Capability.VERIFIED_TERMINATION].detail
        assert "Job" in detail
    else:
        assert "1.27" in (report.error or "")


def test_job_manifest_runs_one_attempt_of_the_verified_pod() -> None:
    current = job_session()
    job: dict[str, Any] = current._manifest(REQUEST, NAME, SANDBOX, EXECUTION)
    pod: dict[str, Any] = session()._manifest(REQUEST, NAME, SANDBOX, EXECUTION)
    assert job["apiVersion"] == "batch/v1"
    assert job["kind"] == "Job"
    assert job["metadata"] == pod["metadata"]
    spec = job["spec"]
    assert isinstance(spec, dict)
    assert {key: spec[key] for key in ("backoffLimit", "completions", "parallelism")} == {
        "backoffLimit": 0,
        "completions": 1,
        "parallelism": 1,
    }
    assert spec["template"] == {
        "metadata": {"labels": pod["metadata"]["labels"]},
        "spec": pod["spec"],
    }  # pyrefly: ignore[bad-index]
    current._validate_job(BOUNDARY, admitted_job(current))


JOB_TAMPERING = {
    "name": _set(("metadata", "name"), "other"),
    "namespace": _set(("metadata", "namespace"), "default"),
    "owner": _set(("metadata", "labels", kubernetes._OWNER_LABEL), "x"),
    "retries": _set(("spec", "backoffLimit"), 6),
    "completions": _set(("spec", "completions"), 2),
    "parallelism": _set(("spec", "parallelism"), 2),
    "suspended": _set(("spec", "suspend"), True),
    "manual selector": _set(("spec", "manualSelector"), True),
    "indexed": _set(("spec", "completionMode"), "Indexed"),
    "pod failure policy": _set(("spec", "podFailurePolicy"), {"rules": []}),
    "per index": _set(("spec", "backoffLimitPerIndex"), 1),
    "success policy": _set(("spec", "successPolicy"), {"rules": []}),
    "selector": _set(("spec", "selector", "matchLabels"), {"app": "x"}),
    "expressions": _set(("spec", "selector", "matchExpressions"), [{"key": "a"}]),
}


@pytest.mark.parametrize("mutation", JOB_TAMPERING.values(), ids=JOB_TAMPERING.keys())
def test_weakened_job_admission_is_rejected(
    mutation: Callable[[dict[str, object]], None],
) -> None:
    current = job_session()
    job = admitted_job(current)
    mutation(job)
    with pytest.raises(SandboxCapabilityError):
        current._validate_job(BOUNDARY, job)


def admitted_job_pod(current: kubernetes._KubernetesSession) -> dict[str, Any]:
    """The admitted Pod a Job controller creates from the session's template."""
    twin = kubernetes._KubernetesSession(
        cluster(), current._limits, current._grace_seconds, current._network
    )
    pod = admitted(twin, REQUEST)
    pod["metadata"] = job_pod()["metadata"]
    current._pods[POD_UID] = (JOB_POD, JOB_POD_UID)
    return pod


def network_job_session() -> kubernetes._KubernetesSession:
    return kubernetes._KubernetesSession(job_cluster(), kubernetes._Limits(), 3, network_plan())


@pytest.mark.parametrize(
    "current", [job_session(), network_job_session()], ids=["plain", "network"]
)
def test_job_pod_is_validated_with_its_controller_labels(
    current: kubernetes._KubernetesSession,
) -> None:
    current._validate(BOUNDARY, admitted_job_pod(current), REQUEST)
    assert current._labels[POD_UID][kubernetes._JOB_UID_LABEL] == POD_UID
    pod = admitted_job_pod(current)
    pod["metadata"]["name"] = NAME  # The Job's name, not its recorded Pod's.
    with pytest.raises(SandboxCapabilityError, match="identity"):
        current._validate(BOUNDARY, pod, REQUEST)


@pytest.mark.parametrize("mutation", TAMPERING.values(), ids=TAMPERING.keys())
def test_weakened_job_pod_admission_is_rejected(
    mutation: Callable[[dict[str, object]], None],
) -> None:
    current = kubernetes._KubernetesSession(job_cluster(), limited_session()._limits, 3)
    pod = admitted_job_pod(current)
    if mutation is TAMPERING["name"]:
        pod["metadata"]["name"] = "other"
    else:
        mutation(pod)
    with pytest.raises((SandboxCapabilityError, SandboxBackendError)):
        current._validate(BOUNDARY, pod, REQUEST)


@pytest.mark.parametrize(
    "labels",
    [
        {kubernetes._JOB_UID_LABEL: "ffffffff-0b0a-4908-8706-050403020100"},
        {kubernetes._UNPREFIXED_JOB_NAME_LABEL: "other"},
        {"app": "web"},
    ],
)
def test_network_mode_rejects_foreign_job_pod_labels(labels: dict[str, str]) -> None:
    current = network_job_session()
    pod = admitted_job_pod(current)
    pod["metadata"]["labels"].update(labels)
    with pytest.raises(SandboxCapabilityError, match="labels"):
        current._validate(BOUNDARY, pod, REQUEST)


def listing(*items: dict[str, Any]) -> bytes:
    return json.dumps({"items": list(items)}).encode()


FOREIGN = "ffffffff-0b0a-4908-8706-050403020100"


@pytest.mark.parametrize(
    "pod",
    [
        job_pod(owner=[]),
        job_pod(owner=[{"kind": "Job", "uid": POD_UID}]),
        job_pod(owner=[{"kind": "Job", "uid": FOREIGN, "controller": True}]),
        job_pod(owner=[{"kind": "ReplicaSet", "uid": POD_UID, "controller": True}]),
        job_pod(
            owner=[
                {"kind": "Job", "uid": POD_UID, "controller": True},
                {"kind": "Job", "uid": POD_UID, "controller": True},
            ]
        ),
        job_pod(uid="not-a-uid"),
        job_pod(name="Not_A_Name"),
    ],
)
def test_job_pods_without_provable_ownership_are_refused(
    pod: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def invoke(*args: object, **kwargs: object) -> tuple[bytes, bytes, int]:
        return listing(pod), b"", 0

    monkeypatch.setattr(kubernetes, "_invoke", invoke)
    with pytest.raises(SandboxBackendError, match="ownership"):
        asyncio.run(job_session()._job_pods(BOUNDARY))


def job_object(uid: str = POD_UID) -> dict[str, Any]:
    return {
        "metadata": {
            "name": NAME,
            "uid": uid,
            "namespace": "isolattice-test",
            "labels": {kubernetes._OWNER_LABEL: SANDBOX, kubernetes._EXECUTION_LABEL: EXECUTION},
        }
    }


def job_api(
    monkeypatch: pytest.MonkeyPatch,
    pods: list[list[dict[str, Any]]],
    job: dict[str, Any] | None,
    calls: list[tuple[str, tuple[str, ...], Any]] | None = None,
) -> None:
    """Fake API: each Pod listing returns the next state; deletions are recorded."""
    states = iter(pods)
    last: list[dict[str, Any]] = []

    async def invoke(
        _: object, operation: str, *args: str, **kwargs: object
    ) -> tuple[bytes, bytes, int]:
        nonlocal last
        if calls is not None:
            calls.append((operation, args, kwargs.get("stdin")))
        if operation == "Job Pod listing":
            assert args[-2] == f"--selector={kubernetes._JOB_UID_LABEL}={POD_UID}"
            last = next(states, last)
            return listing(*last), b"", 0
        if operation == "Job inspection":
            return (json.dumps(job).encode() if job is not None else b""), b"", 0
        return b"", b"", 0

    monkeypatch.setattr(kubernetes, "_invoke", invoke)


def test_await_job_pod_records_the_single_controller_pod(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(kubernetes.asyncio, "sleep", _no_sleep)
    job_api(monkeypatch, [[], [job_pod()]], job_object())
    current = job_session()
    pod = asyncio.run(current._await_job_pod(BOUNDARY))
    assert pod["metadata"]["uid"] == JOB_POD_UID  # pyrefly: ignore[bad-index]
    assert current._pod_ref(BOUNDARY) == (JOB_POD, JOB_POD_UID)
    assert current._pod_name(BOUNDARY) == JOB_POD


async def _no_sleep(_: float) -> None:
    return None


@pytest.mark.parametrize(
    ("pods", "job", "error", "match"),
    [
        (
            [[job_pod(), job_pod(uid=FOREIGN, name=f"{NAME}-zzzzz")]],
            job_object(),
            SandboxCapabilityError,
            "several Pods",
        ),
        ([[]], None, kubernetes.SandboxExecutionError, "disappeared"),
        ([[]], job_object(FOREIGN), SandboxBackendError, "Job UID changed"),
    ],
)
def test_await_job_pod_fails_closed(
    pods: list[list[dict[str, Any]]],
    job: dict[str, Any] | None,
    error: type[Exception],
    match: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    job_api(monkeypatch, pods, job)
    current = job_session()
    with pytest.raises(error, match=match):
        asyncio.run(current._await_job_pod(BOUNDARY))
    assert current._pod_ref(BOUNDARY) is None


def test_await_job_pod_times_out(monkeypatch: pytest.MonkeyPatch) -> None:
    job_api(monkeypatch, [[]], job_object())
    current = kubernetes._KubernetesSession(
        dataclasses.replace(job_cluster(), startup_timeout=0.05), kubernetes._Limits(), 3
    )
    with pytest.raises(kubernetes.SandboxExecutionError, match="startup timeout"):
        asyncio.run(current._await_job_pod(BOUNDARY))


def test_unknown_job_pod_is_never_inspected_or_attached(monkeypatch: pytest.MonkeyPatch) -> None:
    async def invoke(*args: object, **kwargs: object) -> tuple[bytes, bytes, int]:
        raise AssertionError("no API call is needed without a recorded Pod")

    monkeypatch.setattr(kubernetes, "_invoke", invoke)
    current = job_session()
    assert asyncio.run(current._inspect(BOUNDARY)) is None
    with pytest.raises(SandboxBackendError, match="no verified Pod"):
        current._pod_name(BOUNDARY)


RUNNING = [{"name": "workload", "state": {"running": {}}}]
EXITED = [{"name": "workload", "state": {"terminated": {"exitCode": 4}}}]


@pytest.mark.parametrize(
    ("pods", "job", "state", "code"),
    [
        ([], None, BoundaryState.ABSENT, None),
        ([], job_object(), BoundaryState.CREATED, None),
        ([job_pod(state=RUNNING)], None, BoundaryState.RUNNING, None),
        ([job_pod(state=EXITED)], job_object(), BoundaryState.EXITED, 4),
        (
            [job_pod(), job_pod(uid=FOREIGN, name=f"{NAME}-zzzzz")],
            job_object(),
            BoundaryState.UNKNOWN,
            None,
        ),
    ],
)
def test_job_driver_observes_the_job_and_its_pods(
    pods: list[dict[str, Any]],
    job: dict[str, Any] | None,
    state: BoundaryState,
    code: int | None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    job_api(monkeypatch, [pods], job)
    driver = kubernetes._KubernetesDriver(job_cluster(), job_session(), BOUNDARY)
    observation = asyncio.run(driver.observe())
    assert observation.state is state
    assert observation.exit_code == code
    assert asyncio.run(driver.exists()) is (bool(pods) or state is BoundaryState.CREATED)


@pytest.mark.parametrize("kind", ["pod", "job"])
def test_replacement_boundary_is_never_treated_as_released(
    kind: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    current = job_session() if kind == "job" else session()
    calls: list[str] = []

    async def invoke(
        _: object, operation: str, *args: str, **kwargs: object
    ) -> tuple[bytes, bytes, int]:
        calls.append(operation)
        return json.dumps({"metadata": {"uid": FOREIGN}}).encode(), b"", 0

    monkeypatch.setattr(kubernetes, "_invoke", invoke)
    inspect = current._inspect_job if kind == "job" else current._inspect
    with pytest.raises(SandboxBackendError, match=f"{kind.capitalize()} UID changed"):
        asyncio.run(inspect(BOUNDARY))
    assert calls == [f"{kind.capitalize()} inspection"]


def test_job_deletion_removes_the_job_before_each_owned_pod(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, tuple[str, ...], Any]] = []
    job_api(monkeypatch, [[job_pod()]], job_object(), calls)
    driver = kubernetes._KubernetesDriver(job_cluster(), job_session(), BOUNDARY)
    asyncio.run(driver.signal(TerminationSignalRequest(force=True)))
    deletions = [
        (op, args, json.loads(body)) for op, args, body in calls if op.endswith("deletion")
    ]  # pyrefly: ignore[bad-argument-type]
    assert [(op, args[1]) for op, args, _ in deletions] == [
        ("Job deletion", f"--raw=/apis/batch/v1/namespaces/isolattice-test/jobs/{NAME}"),
        ("Pod deletion", f"--raw=/api/v1/namespaces/isolattice-test/pods/{JOB_POD}"),
    ]
    job_body, pod_body = (body for _, _, body in deletions)
    assert job_body["preconditions"] == {"uid": POD_UID}
    assert job_body["propagationPolicy"] == "Foreground"
    assert pod_body["preconditions"] == {"uid": JOB_POD_UID}
    assert job_body["gracePeriodSeconds"] == pod_body["gracePeriodSeconds"] == 1


def test_job_network_policy_is_owned_by_the_job() -> None:
    policy: dict[str, Any] = network_plan().policy(
        name=NAME,
        namespace="isolattice-test",
        labels={},
        selector={kubernetes._EXECUTION_LABEL: EXECUTION},
        owner_uid=POD_UID,
        owner_kind="Job",
        owner_api_version="batch/v1",
    )
    assert policy["metadata"]["ownerReferences"] == [
        {"apiVersion": "batch/v1", "kind": "Job", "name": NAME, "uid": POD_UID}
    ]


def test_job_recovery_refuses_an_unrecorded_pod_before_deleting_the_job(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    standalone = "3f0e0d0c-0b0a-4908-8706-050403020100"
    namespace_uid = "5f0e0d0c-0b0a-4908-8706-050403020100"
    other = "d" * 32
    controlled = job_pod()
    controlled["metadata"]["name"] = f"isolattice-{EXECUTION}-x7k2p"
    terminated: list[tuple[bool, Boundary]] = []
    operations: list[str] = []

    async def probe(self: KubernetesBackend) -> kubernetes._Cluster:
        return dataclasses.replace(job_cluster(), namespace_uid=namespace_uid)

    async def invoke(
        _: object, operation: str, *args: str, **kwargs: object
    ) -> tuple[bytes, bytes, int]:
        operations.append(operation)
        if operation == "owned Job recovery listing":
            return owned_listing((POD_UID, NAME, EXECUTION)), b"", 0
        assert operation == "owned Pod recovery listing"
        pods = json.loads(owned_listing((standalone, f"isolattice-{other}", other)))["items"]
        return listing(controlled, *pods), b"", 0

    async def terminate(
        self: kubernetes._KubernetesSession, request: BoundaryTerminationRequest, /
    ) -> TerminationReport:
        boundary = request.boundary
        terminated.append((self._cluster.jobs, boundary))
        return TerminationReport(boundary.boundary_id, 1, 2, "terminated", True)

    monkeypatch.setattr(KubernetesBackend, "_probe", probe)
    monkeypatch.setattr(kubernetes, "_invoke", invoke)
    monkeypatch.setattr(kubernetes._KubernetesSession, "terminate", terminate)
    target = backend()
    recovery = RecoveryState(
        f"{type(target).__module__}:{type(target).__qualname__}",
        "ab" * 32,
        True,
        (
            RecoveryResource("namespace", "isolattice-test", namespace_uid),
            RecoveryResource("job-pod", JOB_POD, JOB_POD_UID, POD_UID),
        ),
        (RecoveryBoundary(EXECUTION, "job", NAME, POD_UID),),
    )
    with pytest.raises(TerminationVerificationError, match="unrecorded"):
        asyncio.run(
            target.reconcile_recoverable(
                RecoverableReconciliationRequest(SANDBOX, SandboxPolicy().termination, recovery)
            )
        )
    assert operations == ["owned Job recovery listing", "owned Pod recovery listing"]
    assert terminated == []


CLAIM = f"isolattice-{SANDBOX}-workspace"
CLAIM_UID = "3f0e0d0c-0b0a-4908-8706-050403020100"
GIB = 2**30


def workspace_backend(**kwargs: Any) -> KubernetesBackend:
    return KubernetesBackend(
        KubernetesBackendConfiguration(
            kubeconfig="kubeconfig",
            context="kind-test",
            namespace="isolattice-test",
            image="alpine",
            workspace_bytes=GIB,
            **kwargs,
        )
    )


def test_workspace_evidence_follows_configuration() -> None:
    plain = kubernetes._report(True, cluster=cluster())
    assert plain.capabilities[Capability.WORKSPACE].state is CapabilityState.UNSUPPORTED
    assert any("nothing persists" in line for line in plain.limitations)
    report = kubernetes._report(True, cluster=cluster(), workspace=True)
    evidence = report.capabilities[Capability.WORKSPACE]
    assert evidence.state is CapabilityState.SUPPORTED
    assert "PersistentVolumeClaim" in evidence.detail
    assert "CSI driver are trusted" in evidence.detail
    assert report.capabilities[Capability.SNAPSHOTS].state is CapabilityState.UNSUPPORTED
    assert any("workspace claim persists" in line for line in report.limitations)
    assert report.limitations[-1] == "Kubernetes API v1.37.0; namespace isolattice-test."
    unavailable = kubernetes._report(False, "down", workspace=True)
    assert unavailable.capabilities[Capability.WORKSPACE].state is CapabilityState.UNSUPPORTED


@pytest.mark.parametrize(
    "kwargs",
    [
        {"workspace_bytes": 0},
        {"workspace_bytes": -1},
        {"workspace_bytes": True},
        {"workspace_bytes": 1.5},
        {"workspace_bytes": 2**63},
        {"workspace_storage_class": "standard"},
        {"workspace_bytes": GIB, "workspace_storage_class": "Bad_Class"},
        {"workspace_bytes": GIB, "workspace_storage_class": ""},
    ],
)
def test_invalid_workspace_configuration_is_rejected(kwargs: dict[str, Any]) -> None:
    with pytest.raises(ValueError, match="workspace_"):
        KubernetesBackend(
            KubernetesBackendConfiguration(
                kubeconfig="k", context="c", namespace="ns", image="alpine", **kwargs
            )
        )


def test_workspace_cannot_require_a_disk_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    async def forbidden(self: KubernetesBackend) -> kubernetes._Cluster:
        raise AssertionError("the cluster must not be contacted")

    monkeypatch.setattr(KubernetesBackend, "_probe", forbidden)
    policy = enabled(
        workspace=True, scratch_bytes=4096, required_capabilities=(Capability.DISK_LIMIT,)
    )
    with pytest.raises(SandboxCapabilityError, match="StorageClass"):
        asyncio.run(workspace_backend().prepare(PreparationRequest(policy, SANDBOX)))


def admitted_claim(manifest: dict[str, Any], uid: str = CLAIM_UID) -> dict[str, Any]:
    """Simulate API-server defaulting on a requested claim."""
    claim = copy.deepcopy(manifest)
    claim["metadata"]["uid"] = uid
    claim["spec"].setdefault("storageClassName", "standard")
    claim["spec"]["resources"]["requests"]["storage"] = "1Gi"
    claim["status"] = {"phase": "Pending"}
    return claim


class ClaimAPI:
    """Fake kubectl for one workspace claim; ``mutate`` alters what admission returns."""

    def __init__(self, mutate: Callable[[dict[str, Any]], None] | None = None) -> None:
        self.mutate = mutate
        self.calls: list[str] = []
        self.manifest: dict[str, Any] | None = None
        self.claim: dict[str, Any] | None = None
        self.deletions: list[dict[str, Any]] = []

    async def __call__(
        self,
        config: kubernetes._Cluster,
        operation: str,
        *args: str,
        stdin: bytes | None = None,
        **kwargs: object,
    ) -> tuple[bytes, bytes, int]:
        self.calls.append(operation)
        if operation == "PersistentVolumeClaim creation":
            assert stdin is not None
            self.manifest = json.loads(stdin)
            self.claim = admitted_claim(self.manifest)
            if self.mutate is not None:
                self.mutate(self.claim)
            return json.dumps(self.claim).encode(), b"", 0
        if operation == "PersistentVolumeClaim reconciliation":
            assert args[:2] == ("get", "persistentvolumeclaim")
            assert args[2] == CLAIM
            return (json.dumps(self.claim).encode() if self.claim else b""), b"", 0
        assert operation == "PersistentVolumeClaim deletion"
        assert stdin is not None
        assert f"--raw=/api/v1/namespaces/{config.namespace}/persistentvolumeclaims/{CLAIM}" in args
        self.deletions.append(json.loads(stdin))
        self.claim = None
        return b"{}", b"", 0


def workspace_session(api: ClaimAPI, storage_class: str | None = None) -> Any:
    current = limited_session()
    asyncio.run(current._allocate_workspace(SANDBOX, GIB, storage_class))
    return current


def test_instance_cleanup_retries_after_a_transient_claim_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def check() -> None:
        current = limited_session()
        current._claim, current._claim_owner = CLAIM, SANDBOX
        attempts = 0

        async def release_claim(name: str, owner: str) -> None:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise SandboxBackendError("API unavailable")

        monkeypatch.setattr(current, "_release_claim", release_claim)
        with pytest.raises(TerminationVerificationError, match="could not be verified"):
            await current.close()
        await current.close()
        await current.close()
        assert attempts == 2

    asyncio.run(check())


@pytest.mark.parametrize("storage_class", [None, "fast-ssd"])
def test_workspace_claim_is_requested_verified_and_released_by_uid(
    storage_class: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    api = ClaimAPI()
    monkeypatch.setattr(kubernetes, "_invoke", api)
    current = workspace_session(api, storage_class)
    assert api.manifest is not None
    assert api.manifest["metadata"] == {
        "name": CLAIM,
        "namespace": "isolattice-test",
        "labels": {kubernetes._OWNER_LABEL: SANDBOX},
    }
    spec = api.manifest["spec"]
    assert spec["accessModes"] == ["ReadWriteOnce"]
    assert spec["volumeMode"] == "Filesystem"
    assert spec["resources"] == {"requests": {"storage": str(GIB)}}
    assert spec.get("storageClassName") == storage_class
    assert current.workspace_path == "/workspace"
    asyncio.run(current.close())
    assert current.workspace_path is None
    assert api.deletions == [
        {"apiVersion": "v1", "kind": "DeleteOptions", "preconditions": {"uid": CLAIM_UID}}
    ]
    assert api.calls[-1] == "PersistentVolumeClaim reconciliation"
    asyncio.run(current.close())
    assert len(api.deletions) == 1


CLAIM_TAMPERING = {
    "name": _set(("metadata", "name"), "other"),
    "namespace": _set(("metadata", "namespace"), "default"),
    "owner": _set(("metadata", "labels", kubernetes._OWNER_LABEL), "x"),
    "shared": _set(("spec", "accessModes"), ["ReadWriteMany"]),
    "block": _set(("spec", "volumeMode"), "Block"),
    "size": _set(("spec", "resources", "requests", "storage"), "2Gi"),
    "class": _set(("spec", "storageClassName"), "slow"),
    "data source": _set(("spec", "dataSource"), {"kind": "PersistentVolumeClaim", "name": "x"}),
    "pre-bound": _set(("spec", "volumeName"), "pv-foreign"),
    "selector": _set(("spec", "selector"), {"matchLabels": {"a": "b"}}),
}


@pytest.mark.parametrize("mutation", CLAIM_TAMPERING.values(), ids=CLAIM_TAMPERING.keys())
def test_weakened_claim_admission_is_rejected(
    mutation: Callable[[dict[str, Any]], None], monkeypatch: pytest.MonkeyPatch
) -> None:
    api = ClaimAPI(mutation)
    monkeypatch.setattr(kubernetes, "_invoke", api)
    with pytest.raises(SandboxCapabilityError, match="workspace claim"):
        workspace_session(api, "fast-ssd")


def test_failed_allocation_releases_the_claim_through_prepare(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def probe(self: KubernetesBackend) -> kubernetes._Cluster:
        return cluster()

    api = ClaimAPI(_set(("spec", "accessModes"), ["ReadWriteMany"]))
    monkeypatch.setattr(KubernetesBackend, "_probe", probe)
    monkeypatch.setattr(kubernetes, "_invoke", api)
    with pytest.raises(SandboxCapabilityError, match="workspace claim"):
        asyncio.run(
            workspace_backend().prepare(PreparationRequest(enabled(workspace=True), SANDBOX))
        )
    assert api.deletions == [
        {"apiVersion": "v1", "kind": "DeleteOptions", "preconditions": {"uid": CLAIM_UID}}
    ]
    assert api.claim is None


@pytest.mark.parametrize("possibly_accepted", [True, False])
def test_uncertain_claim_creation_without_original_uid_is_not_deleted(
    possibly_accepted: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    api = ClaimAPI()
    api.claim = admitted_claim(
        {
            "metadata": {
                "name": CLAIM,
                "namespace": "isolattice-test",
                "labels": {kubernetes._OWNER_LABEL: SANDBOX},
            },
            "spec": {"resources": {"requests": {}}},
        }
    )

    async def invoke(
        config: kubernetes._Cluster, operation: str, *args: str, **kwargs: Any
    ) -> tuple[bytes, bytes, int]:
        if operation == "PersistentVolumeClaim creation":
            raise CommandError("timed out", possibly_accepted=possibly_accepted)
        return await api(config, operation, *args, **kwargs)

    monkeypatch.setattr(kubernetes, "_invoke", invoke)
    current = limited_session()
    expected_error = TerminationVerificationError if possibly_accepted else CommandError
    with pytest.raises(expected_error):
        asyncio.run(current._allocate_workspace(SANDBOX, GIB, None))
    assert current.workspace_path is None
    if possibly_accepted:
        with pytest.raises(TerminationVerificationError, match="remains uncertain"):
            asyncio.run(current.close())
        assert api.claim is not None
        assert api.deletions == []
    else:
        asyncio.run(current.close())
        # A rejected create allocated nothing; a same-named claim is never touched.
        assert api.deletions == []
        assert api.calls == []


def test_claim_release_never_deletes_a_replacement_or_unlabelled_claim(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    api = ClaimAPI()
    monkeypatch.setattr(kubernetes, "_invoke", api)
    current = workspace_session(api)
    assert api.claim is not None
    api.claim["metadata"]["uid"] = "4f0e0d0c-0b0a-4908-8706-050403020100"
    with pytest.raises(TerminationVerificationError, match="could not be verified"):
        asyncio.run(current.close())
    assert api.deletions == []

    unverified = limited_session()
    unverified._claim, unverified._claim_owner = CLAIM, SANDBOX
    unverified._claim_uid = api.claim["metadata"]["uid"]
    api.claim["metadata"]["labels"] = {}
    with pytest.raises(TerminationVerificationError, match="could not be verified"):
        asyncio.run(unverified.close())
    assert api.deletions == []


def test_claim_that_never_disappears_fails_verification(monkeypatch: pytest.MonkeyPatch) -> None:
    api = ClaimAPI()
    monkeypatch.setattr(kubernetes, "_invoke", api)
    current = workspace_session(api)
    current._cluster = dataclasses.replace(current._cluster, startup_timeout=0.05)
    stuck = api.claim

    async def protected(
        config: kubernetes._Cluster, operation: str, *args: str, **kwargs: Any
    ) -> tuple[bytes, bytes, int]:
        result = await api(config, operation, *args, **kwargs)
        api.claim = stuck  # pvc-protection keeps a claim that a Pod still mounts.
        return result

    monkeypatch.setattr(kubernetes, "_invoke", protected)
    with pytest.raises(TerminationVerificationError, match=CLAIM):
        asyncio.run(current.close())


def test_workspace_pods_mount_exactly_the_owned_claim(monkeypatch: pytest.MonkeyPatch) -> None:
    api = ClaimAPI()
    monkeypatch.setattr(kubernetes, "_invoke", api)
    current = workspace_session(api)
    pod = current._manifest(REQUEST, NAME, SANDBOX, EXECUTION)
    spec: Any = pod["spec"]
    assert spec["volumes"][1] == {
        "name": "workspace",
        "persistentVolumeClaim": {"claimName": CLAIM},
    }
    assert spec["containers"][0]["volumeMounts"] == [
        {"name": "scratch", "mountPath": "/tmp"},
        {"name": "workspace", "mountPath": "/workspace"},
    ]
    assert spec["securityContext"]["fsGroup"] == 65534
    current._validate(BOUNDARY, admitted(current, REQUEST), REQUEST)


WORKSPACE_TAMPERING = {
    "claim": _set(("spec", "volumes", 1, "persistentVolumeClaim", "claimName"), "foreign"),
    "read only": _set(("spec", "volumes", 1, "persistentVolumeClaim", "readOnly"), True),
    "dropped": lambda pod: pod["spec"]["volumes"].pop(),
    "extra": lambda pod: pod["spec"]["volumes"].append({"name": "x", "emptyDir": {}}),
    "mount path": _set((*C, "volumeMounts", 1, "mountPath"), "/"),
    "sub path": _set((*C, "volumeMounts", 1, "subPath"), "x"),
    "group": _set(("spec", "securityContext", "fsGroup"), 0),
    "group policy": _set(("spec", "securityContext", "fsGroupChangePolicy"), "Always"),
}


@pytest.mark.parametrize("mutation", WORKSPACE_TAMPERING.values(), ids=WORKSPACE_TAMPERING.keys())
def test_weakened_workspace_admission_is_rejected(
    mutation: Callable[[dict[str, Any]], None], monkeypatch: pytest.MonkeyPatch
) -> None:
    api = ClaimAPI()
    monkeypatch.setattr(kubernetes, "_invoke", api)
    current = workspace_session(api)
    pod = copy.deepcopy(admitted(current, REQUEST))
    mutation(pod)
    with pytest.raises(SandboxCapabilityError):
        current._validate(BOUNDARY, pod, REQUEST)


def test_recovery_releases_original_claim_after_identity_checks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    api = ClaimAPI()
    namespace_uid = "5f0e0d0c-0b0a-4908-8706-050403020100"
    api.claim = admitted_claim(
        {
            "metadata": {
                "name": CLAIM,
                "namespace": "isolattice-test",
                "labels": {kubernetes._OWNER_LABEL: SANDBOX},
            },
            "spec": {"resources": {"requests": {}}},
        }
    )
    order: list[str] = []

    async def probe(self: KubernetesBackend) -> kubernetes._Cluster:
        return dataclasses.replace(cluster(), namespace_uid=namespace_uid)

    async def invoke(
        config: kubernetes._Cluster, operation: str, *args: str, **kwargs: Any
    ) -> tuple[bytes, bytes, int]:
        order.append(operation)
        if operation == "owned Pod recovery listing":
            return owned_listing(), b"", 0
        if operation == "owned PersistentVolumeClaim recovery listing":
            assert f"--selector={kubernetes._OWNER_LABEL}={SANDBOX}" in args
            return json.dumps({"items": [api.claim] if api.claim else []}).encode(), b"", 0
        if operation == "owned NetworkPolicy recovery listing":
            return owned_listing(), b"", 0
        return await api(config, operation, *args, **kwargs)

    monkeypatch.setattr(KubernetesBackend, "_probe", probe)
    monkeypatch.setattr(kubernetes, "_invoke", invoke)
    target = workspace_backend()
    recovery = RecoveryState(
        f"{type(target).__module__}:{type(target).__qualname__}",
        "ab" * 32,
        True,
        (
            RecoveryResource("namespace", "isolattice-test", namespace_uid),
            RecoveryResource("pvc", CLAIM, CLAIM_UID),
        ),
        (),
    )
    assert (
        asyncio.run(
            target.reconcile_recoverable(
                RecoverableReconciliationRequest(SANDBOX, SandboxPolicy().termination, recovery)
            )
        )
        == ()
    )
    assert order[:3] == [
        "owned Pod recovery listing",
        "owned PersistentVolumeClaim recovery listing",
        "owned NetworkPolicy recovery listing",
    ]
    assert api.deletions == [
        {"apiVersion": "v1", "kind": "DeleteOptions", "preconditions": {"uid": CLAIM_UID}}
    ]
    # A second pass finds nothing left to release.
    order.clear()
    asyncio.run(
        target.reconcile_recoverable(
            RecoverableReconciliationRequest(SANDBOX, SandboxPolicy().termination, recovery)
        )
    )
    assert "PersistentVolumeClaim deletion" not in order


def test_recovery_does_not_delete_a_claim_replaced_after_inspection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    api = ClaimAPI()
    namespace_uid = "5f0e0d0c-0b0a-4908-8706-050403020100"
    claim = admitted_claim(
        {
            "metadata": {
                "name": CLAIM,
                "namespace": "isolattice-test",
                "labels": {kubernetes._OWNER_LABEL: SANDBOX},
            },
            "spec": {"resources": {"requests": {}}},
        }
    )
    api.claim = claim
    replacement_uid = "4f0e0d0c-0b0a-4908-8706-050403020100"
    inspections = 0

    async def probe(self: KubernetesBackend) -> kubernetes._Cluster:
        return dataclasses.replace(cluster(), namespace_uid=namespace_uid)

    async def invoke(
        config: kubernetes._Cluster, operation: str, *args: str, **kwargs: Any
    ) -> tuple[bytes, bytes, int]:
        nonlocal inspections
        if operation == "owned Pod recovery listing":
            return owned_listing(), b"", 0
        if operation == "owned PersistentVolumeClaim recovery listing":
            return json.dumps({"items": [api.claim]}).encode(), b"", 0
        if operation == "owned NetworkPolicy recovery listing":
            return owned_listing(), b"", 0
        if operation == "PersistentVolumeClaim reconciliation":
            inspections += 1
            result = await api(config, operation, *args, **kwargs)
            if inspections == 1:
                api.claim = admitted_claim(claim, uid=replacement_uid)
            return result
        return await api(config, operation, *args, **kwargs)

    monkeypatch.setattr(KubernetesBackend, "_probe", probe)
    monkeypatch.setattr(kubernetes, "_invoke", invoke)
    target = workspace_backend()
    recovery = RecoveryState(
        f"{type(target).__module__}:{type(target).__qualname__}",
        "ab" * 32,
        True,
        (
            RecoveryResource("namespace", "isolattice-test", namespace_uid),
            RecoveryResource("pvc", CLAIM, CLAIM_UID),
        ),
        (),
    )
    with pytest.raises(TerminationVerificationError, match="could not be verified"):
        asyncio.run(
            target.reconcile_recoverable(
                RecoverableReconciliationRequest(SANDBOX, SandboxPolicy().termination, recovery)
            )
        )
    assert api.deletions == []
    assert api.claim is not None
    assert api.claim["metadata"]["uid"] == replacement_uid


@pytest.mark.parametrize("prepared", [True, False], ids=["prepared", "interrupted"])
@pytest.mark.parametrize("replaced", [False, True])
def test_durable_workspace_recovery_uses_the_original_claim_uid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, replaced: bool, prepared: bool
) -> None:
    pytest.importorskip("aiohttp", minversion="3.14.5")
    from isolattice.remote._journal import Journal

    api = ClaimAPI()
    namespace_uid = "5f0e0d0c-0b0a-4908-8706-050403020100"

    async def probe(self: KubernetesBackend) -> kubernetes._Cluster:
        return dataclasses.replace(cluster(), namespace_uid=namespace_uid)

    async def invoke(
        config: kubernetes._Cluster, operation: str, *args: str, **kwargs: Any
    ) -> tuple[bytes, bytes, int]:
        if operation == "owned Pod recovery listing":
            return owned_listing(), b"", 0
        if operation == "owned PersistentVolumeClaim recovery listing":
            return json.dumps({"items": [api.claim] if api.claim else []}).encode(), b"", 0
        if operation == "owned NetworkPolicy recovery listing":
            return owned_listing(), b"", 0
        return await api(config, operation, *args, **kwargs)

    monkeypatch.setattr(KubernetesBackend, "_probe", probe)
    monkeypatch.setattr(kubernetes, "_invoke", invoke)
    monkeypatch.setattr(kubernetes.asyncio, "sleep", _no_sleep)
    target = workspace_backend()

    async def check() -> None:
        path = tmp_path / "workspace-recovery.sqlite3"
        journal = Journal(path)
        await journal.open()
        await journal.begin_operation("alice", "key", "digest", SANDBOX)
        backend_key = f"{type(target).__module__}:{type(target).__qualname__}"
        token = "ab" * 32
        await journal.begin_recovery(SANDBOX, backend_key, token)

        async def record(resource: RecoveryResource) -> None:
            await journal.record_resource(SANDBOX, resource)

        await target.prepare_recoverable(
            RecoverablePreparationRequest(
                enabled(workspace=True), SANDBOX, RecoveryContext(token, record)
            )
        )
        if prepared:
            await journal.recovery_ready(SANDBOX)
        await journal.close()
        if replaced:
            assert api.claim is not None
            api.claim["metadata"]["uid"] = "6f0e0d0c-0b0a-4908-8706-050403020100"
        reopened = Journal(path)
        await reopened.open()
        try:
            recovery = await reopened.recovery(SANDBOX)
            assert recovery is not None
            assert recovery.ready is prepared
            assert RecoveryResource("pvc-intent", CLAIM) in recovery.resources
            assert RecoveryResource("pvc", CLAIM, CLAIM_UID) in recovery.resources
            if replaced:
                with pytest.raises(TerminationVerificationError, match="unrecorded"):
                    await target.reconcile_recoverable(
                        RecoverableReconciliationRequest(
                            SANDBOX, SandboxPolicy().termination, recovery
                        )
                    )
                assert api.claim is not None
                assert api.deletions == []
            else:
                assert (
                    await target.reconcile_recoverable(
                        RecoverableReconciliationRequest(
                            SANDBOX, SandboxPolicy().termination, recovery
                        )
                    )
                    == ()
                )
                assert api.deletions == [
                    {
                        "apiVersion": "v1",
                        "kind": "DeleteOptions",
                        "preconditions": {"uid": CLAIM_UID},
                    }
                ]
        finally:
            await reopened.close()

    asyncio.run(check())


@pytest.mark.parametrize("problem", ["missing", "uncertain", "boundary", "namespace", "unrecorded"])
def test_durable_recovery_rejects_ambiguous_evidence_before_deletion(
    monkeypatch: pytest.MonkeyPatch, problem: str
) -> None:
    namespace_uid = "5f0e0d0c-0b0a-4908-8706-050403020100"
    calls: list[str] = []

    async def probe(self: KubernetesBackend) -> kubernetes._Cluster:
        return dataclasses.replace(cluster(), namespace_uid=namespace_uid)

    async def invoke(
        config: kubernetes._Cluster, operation: str, *args: str, **kwargs: Any
    ) -> tuple[bytes, bytes, int]:
        calls.append(operation)
        assert operation == "owned Pod recovery listing"
        if problem == "unrecorded":
            return owned_listing((POD_UID, NAME, EXECUTION)), b"", 0
        return owned_listing(), b"", 0

    monkeypatch.setattr(KubernetesBackend, "_probe", probe)
    monkeypatch.setattr(kubernetes, "_invoke", invoke)
    target = backend()
    evidence: RecoveryState | None = RecoveryState(
        f"{type(target).__module__}:{type(target).__qualname__}",
        "ab" * 32,
        problem not in ("uncertain", "boundary"),
        (
            RecoveryResource(
                "namespace",
                "isolattice-test",
                CLAIM_UID if problem == "namespace" else namespace_uid,
            ),
            # An intent without its confirmed UID means creation may have happened.
            *((RecoveryResource("pvc-intent", CLAIM),) if problem == "uncertain" else ()),
        ),
        (RecoveryBoundary(EXECUTION, "pod", NAME, POD_UID),) if problem == "boundary" else (),
    )
    if problem == "missing":
        evidence = None
    with pytest.raises(TerminationVerificationError):
        asyncio.run(
            target.reconcile_recoverable(
                RecoverableReconciliationRequest(SANDBOX, SandboxPolicy().termination, evidence)
            )
        )
    assert all("deletion" not in operation for operation in calls)


def test_unprepared_recovery_without_allocation_intents_contacts_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []

    async def probe(self: KubernetesBackend) -> kubernetes._Cluster:
        calls.append("probe")
        return cluster()

    async def invoke(
        config: kubernetes._Cluster, operation: str, *args: str, **kwargs: Any
    ) -> tuple[bytes, bytes, int]:
        calls.append(operation)
        return b"", b"", 0

    monkeypatch.setattr(KubernetesBackend, "_probe", probe)
    monkeypatch.setattr(kubernetes, "_invoke", invoke)
    target = backend()
    evidence = RecoveryState(
        f"{type(target).__module__}:{type(target).__qualname__}",
        "ab" * 32,
        False,
        (RecoveryResource("namespace", "isolattice-test", "5f0e0d0c-0b0a-4908-8706-050403020100"),),
        (),
    )
    reports = asyncio.run(
        target.reconcile_recoverable(
            RecoverableReconciliationRequest(SANDBOX, SandboxPolicy().termination, evidence)
        )
    )
    assert reports == ()
    assert calls == []


def test_durable_recovery_refuses_an_existing_claim_without_an_original_uid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    namespace_uid = "5f0e0d0c-0b0a-4908-8706-050403020100"
    api = ClaimAPI()
    api.claim = admitted_claim(
        {
            "metadata": {
                "name": CLAIM,
                "namespace": "isolattice-test",
                "labels": {kubernetes._OWNER_LABEL: SANDBOX},
            },
            "spec": {"resources": {"requests": {}}},
        }
    )

    async def probe(self: KubernetesBackend) -> kubernetes._Cluster:
        return dataclasses.replace(cluster(), namespace_uid=namespace_uid)

    async def invoke(
        config: kubernetes._Cluster, operation: str, *args: str, **kwargs: Any
    ) -> tuple[bytes, bytes, int]:
        if operation == "owned Pod recovery listing":
            return owned_listing(), b"", 0
        if operation == "owned PersistentVolumeClaim recovery listing":
            return json.dumps({"items": [api.claim] if api.claim else []}).encode(), b"", 0
        if operation == "owned NetworkPolicy recovery listing":
            return owned_listing(), b"", 0
        return await api(config, operation, *args, **kwargs)

    monkeypatch.setattr(KubernetesBackend, "_probe", probe)
    monkeypatch.setattr(kubernetes, "_invoke", invoke)
    target = workspace_backend()
    recovery = RecoveryState(
        f"{type(target).__module__}:{type(target).__qualname__}",
        "ab" * 32,
        True,
        (RecoveryResource("namespace", "isolattice-test", namespace_uid),),
        (),
    )
    with pytest.raises(TerminationVerificationError, match="unrecorded"):
        asyncio.run(
            target.reconcile_recoverable(
                RecoverableReconciliationRequest(SANDBOX, SandboxPolicy().termination, recovery)
            )
        )
    assert api.claim is not None
    assert api.deletions == []


@pytest.mark.parametrize(
    "problem",
    [
        "none",
        "gone",
        "pod-replaced",
        "owner-missing",
        "policy-missing",
        "policy-replaced",
        "policy-intent",
        "pending",
    ],
)
def test_durable_pod_recovery_validates_every_identity_before_termination(
    monkeypatch: pytest.MonkeyPatch, problem: str
) -> None:
    namespace_uid = "5f0e0d0c-0b0a-4908-8706-050403020100"
    policy_uid = "6f0e0d0c-0b0a-4908-8706-050403020100"
    replacement = "7f0e0d0c-0b0a-4908-8706-050403020100"
    terminated: list[str] = []
    target = backend()
    resources = [RecoveryResource("namespace", "isolattice-test", namespace_uid)]
    if problem in ("policy-replaced", "none"):
        resources.append(RecoveryResource("networkpolicy-intent", NAME, owner_id=POD_UID))
        resources.append(RecoveryResource("networkpolicy", NAME, policy_uid, POD_UID))
    elif problem == "policy-intent":
        resources.append(RecoveryResource("networkpolicy-intent", NAME, owner_id=POD_UID))
    recovery = RecoveryState(
        f"{type(target).__module__}:{type(target).__qualname__}",
        "ab" * 32,
        True,
        tuple(resources),
        (
            RecoveryBoundary(EXECUTION)
            if problem == "pending"
            else RecoveryBoundary(EXECUTION, "pod", NAME, POD_UID),
        ),
    )

    async def probe(self: KubernetesBackend) -> kubernetes._Cluster:
        return dataclasses.replace(cluster(), namespace_uid=namespace_uid)

    async def invoke(
        config: kubernetes._Cluster, operation: str, *args: str, **kwargs: Any
    ) -> tuple[bytes, bytes, int]:
        if operation == "owned Pod recovery listing":
            if problem in ("gone", "owner-missing"):
                return owned_listing(), b"", 0
            uid = replacement if problem == "pod-replaced" else POD_UID
            return owned_listing((uid, NAME, EXECUTION)), b"", 0
        if operation == "owned PersistentVolumeClaim recovery listing":
            return owned_listing(), b"", 0
        if operation == "owned NetworkPolicy recovery listing":
            if problem in ("gone", "owner-missing"):
                return owned_listing(), b"", 0
            uid = replacement if problem == "policy-replaced" else policy_uid
            return owned_listing((uid, NAME, EXECUTION)), b"", 0
        if operation == "Pod inspection":
            if problem == "gone":
                return b"", b"", 0
            labels = {kubernetes._OWNER_LABEL: SANDBOX, kubernetes._EXECUTION_LABEL: EXECUTION}
            if problem == "owner-missing":
                labels.pop(kubernetes._OWNER_LABEL)
            return (
                json.dumps(
                    {
                        "metadata": {
                            "name": NAME,
                            "namespace": config.namespace,
                            "uid": POD_UID,
                            "labels": labels,
                        }
                    }
                ).encode(),
                b"",
                0,
            )
        if operation == "NetworkPolicy reconciliation":
            if problem in ("gone", "owner-missing"):
                return b"", b"", 0
            network_policy = network_plan().policy(
                name=NAME,
                namespace=config.namespace,
                labels={kubernetes._OWNER_LABEL: SANDBOX, kubernetes._EXECUTION_LABEL: EXECUTION},
                selector={},
                owner_uid=POD_UID,
            )
            _set(("metadata", "uid"), replacement if problem == "policy-replaced" else policy_uid)(
                network_policy
            )
            return json.dumps(network_policy).encode(), b"", 0
        assert operation == "PersistentVolumeClaim reconciliation"
        return b"", b"", 0

    async def terminate(self: object, request: BoundaryTerminationRequest, /) -> TerminationReport:
        boundary = request.boundary
        terminated.append(boundary.boundary_id)
        return TerminationReport(boundary.boundary_id, 1, 2, "terminated", True)

    monkeypatch.setattr(KubernetesBackend, "_probe", probe)
    monkeypatch.setattr(kubernetes, "_invoke", invoke)
    monkeypatch.setattr(kubernetes._KubernetesSession, "terminate", terminate)
    if problem in ("none", "gone"):
        reports = asyncio.run(
            target.reconcile_recoverable(
                RecoverableReconciliationRequest(SANDBOX, SandboxPolicy().termination, recovery)
            )
        )
        assert len(reports) == 1
        assert terminated == [POD_UID]
    else:
        with pytest.raises((SandboxBackendError, TerminationVerificationError)):
            asyncio.run(
                target.reconcile_recoverable(
                    RecoverableReconciliationRequest(SANDBOX, SandboxPolicy().termination, recovery)
                )
            )
        assert terminated == []


@pytest.mark.parametrize("failure", ["error", "unknown", "wrong-identity", "unreleased"])
def test_reconcile_retains_workspace_until_pod_release_is_verified(
    monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    api = ClaimAPI()
    namespace_uid = "5f0e0d0c-0b0a-4908-8706-050403020100"
    api.claim = admitted_claim(
        {
            "metadata": {
                "name": CLAIM,
                "namespace": "isolattice-test",
                "labels": {kubernetes._OWNER_LABEL: SANDBOX},
            },
            "spec": {"resources": {"requests": {}}},
        }
    )
    attempts = 0

    async def probe(self: KubernetesBackend) -> kubernetes._Cluster:
        return dataclasses.replace(cluster(), namespace_uid=namespace_uid)

    async def invoke(
        config: kubernetes._Cluster, operation: str, *args: str, **kwargs: Any
    ) -> tuple[bytes, bytes, int]:
        if operation == "owned Pod recovery listing":
            return owned_listing((POD_UID, NAME, EXECUTION)), b"", 0
        if operation == "owned PersistentVolumeClaim recovery listing":
            return json.dumps({"items": [api.claim] if api.claim else []}).encode(), b"", 0
        if operation == "owned NetworkPolicy recovery listing":
            return owned_listing(), b"", 0
        if operation == "Pod inspection":
            return (
                json.dumps(
                    {
                        "metadata": {
                            "name": NAME,
                            "namespace": config.namespace,
                            "uid": POD_UID,
                            "labels": {
                                kubernetes._OWNER_LABEL: SANDBOX,
                                kubernetes._EXECUTION_LABEL: EXECUTION,
                            },
                        }
                    }
                ).encode(),
                b"",
                0,
            )
        if operation == "NetworkPolicy reconciliation":
            return b"", b"", 0
        return await api(config, operation, *args, **kwargs)

    async def terminate(self: object, request: BoundaryTerminationRequest, /) -> TerminationReport:
        boundary = request.boundary
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            if failure == "unknown":
                return TerminationReport(boundary.boundary_id, 1, 1, "unknown", False)
            if failure == "wrong-identity":
                return TerminationReport("different-boundary", 1, 2, "terminated", True)
            if failure == "unreleased":
                return TerminationReport(boundary.boundary_id, 1, 2, "terminated", False)
            raise TerminationVerificationError("injected unknown pod state")
        return TerminationReport(boundary.boundary_id, 1, 2, "terminated", True)

    monkeypatch.setattr(KubernetesBackend, "_probe", probe)
    monkeypatch.setattr(kubernetes, "_invoke", invoke)
    monkeypatch.setattr(kubernetes._KubernetesSession, "terminate", terminate)
    target = workspace_backend()
    recovery = RecoveryState(
        f"{type(target).__module__}:{type(target).__qualname__}",
        "ab" * 32,
        True,
        (
            RecoveryResource("namespace", "isolattice-test", namespace_uid),
            RecoveryResource("pvc", CLAIM, CLAIM_UID),
        ),
        (RecoveryBoundary(EXECUTION, "pod", NAME, POD_UID),),
    )
    with pytest.raises(TerminationVerificationError):
        asyncio.run(
            target.reconcile_recoverable(
                RecoverableReconciliationRequest(SANDBOX, SandboxPolicy().termination, recovery)
            )
        )
    assert api.claim is not None
    assert api.deletions == []
    reports = asyncio.run(
        target.reconcile_recoverable(
            RecoverableReconciliationRequest(SANDBOX, SandboxPolicy().termination, recovery)
        )
    )
    assert len(reports) == 1
    assert reports[0].resources_released
    assert attempts == 2
    assert len(api.deletions) == 1


def test_reconcile_refuses_a_misnamed_owner_labelled_claim(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def probe(self: KubernetesBackend) -> kubernetes._Cluster:
        return dataclasses.replace(cluster(), namespace_uid="5f0e0d0c-0b0a-4908-8706-050403020100")

    async def invoke(
        config: kubernetes._Cluster, operation: str, *args: str, **kwargs: Any
    ) -> tuple[bytes, bytes, int]:
        if operation == "owned Pod recovery listing":
            return owned_listing(), b"", 0
        assert operation == "owned PersistentVolumeClaim recovery listing"
        foreign = {
            "metadata": {
                "name": "data",
                "uid": CLAIM_UID,
                "labels": {kubernetes._OWNER_LABEL: SANDBOX},
            }
        }
        return json.dumps({"items": [foreign]}).encode(), b"", 0

    monkeypatch.setattr(KubernetesBackend, "_probe", probe)
    monkeypatch.setattr(kubernetes, "_invoke", invoke)
    target = workspace_backend()
    recovery = RecoveryState(
        f"{type(target).__module__}:{type(target).__qualname__}",
        "ab" * 32,
        True,
        (RecoveryResource("namespace", "isolattice-test", "5f0e0d0c-0b0a-4908-8706-050403020100"),),
        (),
    )
    with pytest.raises(TerminationVerificationError, match="unrecorded"):
        asyncio.run(
            target.reconcile_recoverable(
                RecoverableReconciliationRequest(SANDBOX, SandboxPolicy().termination, recovery)
            )
        )
