"""Customization extension points: contracts, plugins, configuration, validators and resolution."""

from __future__ import annotations

import asyncio
import sys
import textwrap
from typing import TYPE_CHECKING, ClassVar

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from isolattice import (
    CONTRACT_VERSION,
    ArtifactSigner,
    ArtifactStore,
    ArtifactVerifier,
    Backend,
    BackendReport,
    BackendResolver,
    BackendSelectionRequest,
    BackendSession,
    BaselinePolicyConfiguration,
    BaselinePolicyValidator,
    Candidate,
    Capability,
    CapabilityEvidence,
    CapabilityResolver,
    CapabilityResolverConfiguration,
    CapabilityState,
    CommandRunner,
    ConfigurationProvider,
    EgressRule,
    EventSink,
    ExtensionPoint,
    MappingConfigurationProvider,
    MappingConfigurationProviderConfiguration,
    NetworkAccess,
    PluginLoadRequest,
    PodmanBackend,
    PolicyLookupRequest,
    PolicyValidator,
    Redactor,
    ResolutionRequest,
    ResourceBudget,
    ResourceController,
    Sandbox,
    SandboxCapabilityError,
    SandboxConfiguration,
    SandboxCreateRequest,
    SandboxPolicy,
    TerminationDriver,
    TerminationPolicy,
    TomlConfigurationProvider,
    TomlConfigurationProviderConfiguration,
    TransportProtocol,
    extension_points,
    load_trusted_plugin,
    policy_from_mapping,
    select_backend,
)
from isolattice.testing import (
    ArtifactStoreCheck,
    AuthenticatorCheck,
    BackendResolverCheck,
    ConfigurationProviderCheck,
    ConformanceError,
    PlacementStrategyCheck,
    PolicyValidatorCheck,
    RedactorCheck,
    check_backend_resolver,
    check_configuration_provider,
    check_policy_validator,
)
from tests.unit.test_async_runtime import FakeBackend, FakeSession

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from isolattice.backend import PreparationRequest


def evidence(*supported: Capability) -> dict[Capability, CapabilityEvidence]:
    return {
        capability: CapabilityEvidence(
            CapabilityState.SUPPORTED if capability in supported else CapabilityState.UNSUPPORTED,
            "test double",
        )
        for capability in Capability
    }


class ReportBackend(Backend):
    def __init__(
        self, name: str, *supported: Capability, available: bool = True, fail: bool = False
    ) -> None:
        self.name = name
        self.supported = supported
        self.available = available
        self.fail = fail
        self.discovered = 0

    async def discover(self) -> BackendReport:
        self.discovered += 1
        if self.fail:
            raise OSError("engine socket missing")
        return BackendReport(
            self.name,
            self.available,
            evidence(*self.supported),
            error=None if self.available else "not installed",
        )

    async def prepare(self, preparation: PreparationRequest, /) -> BackendSession:
        raise SandboxCapabilityError("this backend enforces nothing")


# Contract versioning


def test_every_public_extension_point_is_versioned() -> None:
    from isolattice.remote import Authenticator, PlacementStrategy, RemoteAdmission

    # Only extension points whose method contracts changed incompatibly are bumped.
    bumped: dict[type[ExtensionPoint], int] = {
        ArtifactSigner: 3,
        ArtifactStore: 4,
        ArtifactVerifier: 3,
        Authenticator: 3,
        Backend: 4,
        BackendResolver: 3,
        BackendSession: 5,
        CommandRunner: 3,
        ConfigurationProvider: 3,
        PlacementStrategy: 3,
        Redactor: 4,
        RemoteAdmission: 3,
        TerminationDriver: 3,
    }
    for point in (
        ArtifactSigner,
        ArtifactStore,
        ArtifactVerifier,
        Authenticator,
        Backend,
        BackendResolver,
        BackendSession,
        CommandRunner,
        ConfigurationProvider,
        EventSink,
        PlacementStrategy,
        PolicyValidator,
        Redactor,
        RemoteAdmission,
        ResourceController,
        TerminationDriver,
    ):
        assert ExtensionPoint in point.__bases__, point
        assert point.contract_version == bumped.get(point, CONTRACT_VERSION), point
    assert extension_points(PodmanBackend) == (Backend,)
    assert extension_points(BaselinePolicyValidator(BaselinePolicyConfiguration())) == (
        PolicyValidator,
    )


def test_matching_contract_pins_are_accepted() -> None:
    class Pinned(PolicyValidator):
        contract_version: ClassVar[int] = CONTRACT_VERSION

        def validate(self, policy: SandboxPolicy) -> None:
            return None

    Pinned().validate(SandboxPolicy())
    assert Pinned.contract_version == CONTRACT_VERSION


def test_incompatible_contract_fails_at_class_definition() -> None:
    with pytest.raises(TypeError, match="targets PolicyValidator contract 99"):

        class FromTheFuture(PolicyValidator):
            contract_version: ClassVar[int] = 99

            def validate(self, policy: SandboxPolicy) -> None:
                return None


@pytest.mark.parametrize("base", [Backend, BackendSession, ResourceController])
def test_outdated_cleanup_contract_is_rejected(base: type[ExtensionPoint]) -> None:
    with pytest.raises(TypeError, match="contract 1"):
        type("Outdated", (base,), {"contract_version": 1})


@pytest.mark.parametrize("version", [None, 0, -1, True, 1.0, "1"])
def test_contract_pins_must_be_positive_ints(version: object) -> None:
    with pytest.raises(TypeError, match="positive int"):
        type("Bad", (PolicyValidator,), {"contract_version": version, "validate": lambda *_: None})


# Trusted plugin loading


@pytest.fixture
def plugin_module(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    name = f"isolattice_test_plugin_{tmp_path.name.replace('-', '_')}"
    (tmp_path / f"{name}.py").write_text(
        textwrap.dedent(
            """
            from isolattice import PolicyValidator, SandboxPolicy

            IMPORTED = True

            class Strict(PolicyValidator):
                def validate(self, policy: SandboxPolicy) -> None:
                    return None

            class Abstract(PolicyValidator):
                pass

            class Holder:
                class Nested(PolicyValidator):
                    def validate(self, policy: SandboxPolicy) -> None:
                        return None
            """
        ),
        encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    yield name
    sys.modules.pop(name, None)


def test_trusted_plugins_load_explicitly(plugin_module: str) -> None:
    strict = f"{plugin_module}:Strict"
    nested = f"{plugin_module}:Holder.Nested"
    loaded = load_trusted_plugin(
        PluginLoadRequest(strict, base=PolicyValidator, trusted={strict, nested})
    )
    assert loaded.__name__ == "Strict"
    assert issubclass(loaded, PolicyValidator)
    assert load_trusted_plugin(
        PluginLoadRequest(nested, base=PolicyValidator, trusted=[nested])
    ).__name__ == ("Nested")


def test_untrusted_plugins_are_refused_before_import(plugin_module: str) -> None:
    reference = f"{plugin_module}:Strict"
    with pytest.raises(PermissionError, match="trusted allowlist"):
        load_trusted_plugin(
            PluginLoadRequest(reference, base=PolicyValidator, trusted={f"{plugin_module}:Other"})
        )
    assert plugin_module not in sys.modules


@pytest.mark.parametrize(
    ("suffix", "base", "error", "match"),
    [
        (":Abstract", PolicyValidator, TypeError, "abstract"),
        (":IMPORTED", PolicyValidator, TypeError, "not a subclass"),
        (":Strict", Backend, TypeError, "not a subclass"),
        (":Missing", PolicyValidator, ImportError, "importable"),
    ],
)
def test_plugin_type_checks(
    plugin_module: str, suffix: str, base: type, error: type[Exception], match: str
) -> None:
    reference = plugin_module + suffix
    with pytest.raises(error, match=match):
        load_trusted_plugin(PluginLoadRequest(reference, base=base, trusted={reference}))


@pytest.mark.parametrize(
    ("reference", "base", "trusted", "error"),
    [
        ("no-colon", PolicyValidator, {"no-colon"}, ValueError),
        ("pkg:", PolicyValidator, {"pkg:"}, ValueError),
        ("pkg.mod:Name; import os", PolicyValidator, set(), ValueError),
        ("pkg:Name", PolicyValidator, "pkg:Name", TypeError),
        ("pkg:Name", PolicyValidator, [1], TypeError),
        ("pkg:Name", SandboxPolicy, {"pkg:Name"}, TypeError),
    ],
)
def test_plugin_arguments_are_validated(
    reference: str, base: type, trusted: object, error: type[Exception]
) -> None:
    with pytest.raises(error):
        load_trusted_plugin(PluginLoadRequest(reference, base=base, trusted=trusted))  # pyrefly: ignore[bad-argument-type]


# Configuration


def test_policy_from_mapping_builds_nested_models() -> None:
    policy = policy_from_mapping(
        {
            "network": "allowlist",
            "egress_allowlist": [{"cidr": "10.0.0.0/8", "ports": [443], "protocol": "TCP"}],
            "memory_bytes": 256 * 1024**2,
            "cpu_cores": 1.5,
            "instance_budget": {"process_limit": 64},
            "required_capabilities": ["network_allowlist", "memory_limit"],
            "execution_timeout": 60,
            "termination": {"graceful_timeout": 1, "attempts": 2},
        }
    )
    assert policy.network is NetworkAccess.ALLOWLIST
    assert policy.egress_allowlist == (EgressRule("10.0.0.0/8", (443,), TransportProtocol.TCP),)
    assert policy.instance_budget == ResourceBudget(process_limit=64)
    assert policy.required_capabilities == (Capability.NETWORK_ALLOWLIST, Capability.MEMORY_LIMIT)
    assert policy.termination == TerminationPolicy(graceful_timeout=1, attempts=2)
    assert policy_from_mapping({}) == SandboxPolicy()


@pytest.mark.parametrize(
    ("data", "error", "match"),
    [
        ({"netwrok": "none"}, ValueError, "unknown keys: netwrok"),
        ({"termination": {"grace": 1}}, ValueError, "unknown keys: grace"),
        ({"instance_budget": {"disk": 1}}, ValueError, "unknown keys: disk"),
        ({"egress_allowlist": [{"cidr": "10.0.0.0/8", "host": "x"}]}, ValueError, "host"),
        ({"network": "internet"}, ValueError, "must be one of"),
        ({"network": 1}, TypeError, "must be a string"),
        ({"required_capabilities": "memory_limit"}, TypeError, "array"),
        ({"required_capabilities": ["teleport"]}, ValueError, "must be one of"),
        ({"memory_bytes": "1G"}, TypeError, "integer"),
        ({"execution_timeout": -1}, ValueError, "positive"),
        ({"termination": []}, TypeError, "table"),
        ({"egress_allowlist": [{"cidr": "10.0.0.0/8", "ports": 443}]}, TypeError, "array"),
    ],
)
def test_policy_from_mapping_refuses_invalid_data(
    data: dict[str, object], error: type[Exception], match: str
) -> None:
    with pytest.raises(error, match=match):
        policy_from_mapping(data)


def _nested_values(children: st.SearchStrategy[object]) -> st.SearchStrategy[object]:
    return st.lists(children, max_size=3) | st.dictionaries(
        st.text(max_size=8), children, max_size=3
    )


_values = st.recursive(
    st.none() | st.booleans() | st.integers() | st.floats() | st.text(max_size=8),
    _nested_values,
    max_leaves=8,
)
_keys = st.sampled_from(
    ["network", "memory_bytes", "termination", "required_capabilities", "egress_allowlist"]
) | st.text(max_size=8)


@settings(max_examples=300)
@given(st.dictionaries(_keys, _values, max_size=4))
def test_policy_parsing_only_returns_policies_or_refuses(data: dict[str, object]) -> None:
    try:
        policy = policy_from_mapping(data)
    except (TypeError, ValueError):
        return
    assert isinstance(policy, SandboxPolicy)


def test_toml_provider_reads_named_policies(tmp_path: Path) -> None:
    path = tmp_path / "policies.toml"
    path.write_text(
        textwrap.dedent(
            """
            [policies.batch]
            memory_bytes = 268435456
            execution_timeout = 600
            required_capabilities = ["memory_limit"]

            [policies.untrusted]
            read_only_root = true

            [policies.untrusted.termination]
            graceful_timeout = 0.5
            """
        ),
        encoding="utf-8",
    )
    provider = TomlConfigurationProvider(TomlConfigurationProviderConfiguration(path))

    async def check() -> None:
        await check_configuration_provider(ConfigurationProviderCheck(provider))
        assert await provider.names() == ("batch", "untrusted")
        batch = await provider.policy(PolicyLookupRequest("batch"))
        assert batch.memory_bytes == 256 * 1024**2
        assert batch.required_capabilities == (Capability.MEMORY_LIMIT,)
        assert (
            await provider.policy(PolicyLookupRequest("untrusted"))
        ).termination.graceful_timeout == 0.5
        with pytest.raises(KeyError):
            await provider.policy(PolicyLookupRequest("missing"))
        path.write_text("[policies.batch]\nexecution_timeout = 5\n", encoding="utf-8")
        assert (await provider.policy(PolicyLookupRequest("batch"))).execution_timeout == 5

    asyncio.run(check())


@pytest.mark.parametrize(
    ("content", "error", "match"),
    [
        ("[policies.a]\nnetwrok = 'none'\n", ValueError, "unknown keys"),
        ("[policies.a]\n[policies.b]\nexecution_timeout = 0\n", ValueError, "positive"),
        ("[settings]\n", ValueError, "unknown top-level keys"),
        ("policies = 3\n", TypeError, "table"),
        ("[policies\n", ValueError, "TOML|Expected|Invalid|invalid"),
    ],
)
def test_toml_provider_refuses_whole_invalid_files(
    tmp_path: Path, content: str, error: type[Exception], match: str
) -> None:
    path = tmp_path / "policies.toml"
    path.write_text(content, encoding="utf-8")
    with pytest.raises(error, match=match):
        asyncio.run(TomlConfigurationProvider(TomlConfigurationProviderConfiguration(path)).names())


def test_toml_provider_bounds_the_file_size(tmp_path: Path) -> None:
    path = tmp_path / "policies.toml"
    path.write_text("# " + "x" * 200 + "\n", encoding="utf-8")
    with pytest.raises(ValueError, match="larger than 64 bytes"):
        asyncio.run(
            TomlConfigurationProvider(
                TomlConfigurationProviderConfiguration(path, max_bytes=64)
            ).names()
        )
    with pytest.raises(ValueError, match="max_bytes"):
        TomlConfigurationProvider(TomlConfigurationProviderConfiguration(path, max_bytes=0))
    with pytest.raises(TypeError):
        TomlConfigurationProvider(TomlConfigurationProviderConfiguration(3))  # pyrefly: ignore[bad-argument-type]


def test_mapping_provider_and_its_conformance() -> None:
    provider = MappingConfigurationProvider(
        MappingConfigurationProviderConfiguration({"default": SandboxPolicy()})
    )
    asyncio.run(check_configuration_provider(ConfigurationProviderCheck(provider)))
    with pytest.raises(TypeError):
        MappingConfigurationProvider(MappingConfigurationProviderConfiguration({"x": object()}))  # pyrefly: ignore[bad-assignment]
    with pytest.raises(ValueError, match="names"):
        MappingConfigurationProvider(
            MappingConfigurationProviderConfiguration({"": SandboxPolicy()})
        )

    class Leaky(ConfigurationProvider):
        async def policy(self, request: PolicyLookupRequest, /) -> SandboxPolicy:
            if not isinstance(request, PolicyLookupRequest):
                raise TypeError("request must be a PolicyLookupRequest")
            return SandboxPolicy()

        async def names(self) -> tuple[str, ...]:
            return ("a",)

    with pytest.raises(ConformanceError, match="KeyError"):
        asyncio.run(check_configuration_provider(ConfigurationProviderCheck(Leaky())))

    class Lenient(Leaky):
        async def policy(self, request: PolicyLookupRequest, /) -> SandboxPolicy:
            return SandboxPolicy()

    with pytest.raises(ConformanceError, match="PolicyLookupRequest"):
        asyncio.run(check_configuration_provider(ConfigurationProviderCheck(Lenient())))
    with pytest.raises(TypeError, match="ConfigurationProvider"):
        ConfigurationProviderCheck(object())  # pyrefly: ignore[bad-argument-type]


# Policy validators


def test_baseline_validator_lists_every_violation() -> None:
    baseline = BaselinePolicyValidator(
        BaselinePolicyConfiguration(
            required_capabilities=(Capability.PROCESS_ISOLATION,),
            allowed_network=(NetworkAccess.NONE,),
            max_execution_timeout=60,
            max_memory_bytes=1024**3,
            require_read_only_root=True,
        )
    )
    good = SandboxPolicy(
        required_capabilities=(Capability.PROCESS_ISOLATION,), memory_bytes=512 * 1024**2
    )
    bad = SandboxPolicy(network=NetworkAccess.ENABLED, execution_timeout=120, read_only_root=False)
    check_policy_validator(PolicyValidatorCheck(baseline, admitted=[good], refused=[bad]))
    with pytest.raises(SandboxCapabilityError) as raised:
        baseline.validate(bad)
    message = str(raised.value)
    for fragment in (
        "process_isolation",
        "network enabled",
        "execution_timeout",
        "memory_bytes",
        "read-only",
    ):
        assert fragment in message


@pytest.mark.parametrize(
    "kwargs",
    [
        {"required_capabilities": ["memory_limit"]},
        {"allowed_network": ()},
        {"allowed_network": "none"},
        {"max_execution_timeout": 0},
        {"max_execution_timeout": float("inf")},
        {"max_memory_bytes": 1.5},
        {"require_read_only_root": 1},
    ],
)
def test_baseline_validator_configuration(kwargs: dict[str, object]) -> None:
    with pytest.raises((TypeError, ValueError)):
        BaselinePolicyConfiguration(**kwargs)  # pyrefly: ignore[bad-argument-type]


def test_validator_conformance_detects_wrong_decisions() -> None:
    class AdmitsAll(PolicyValidator):
        def validate(self, policy: SandboxPolicy) -> None:
            return None

    with pytest.raises(ConformanceError, match="did not raise"):
        check_policy_validator(
            PolicyValidatorCheck(AdmitsAll(), admitted=[], refused=[SandboxPolicy()])
        )
    with pytest.raises(ConformanceError, match="refused"):
        check_policy_validator(
            PolicyValidatorCheck(
                BaselinePolicyValidator(BaselinePolicyConfiguration(max_execution_timeout=1)),
                admitted=[SandboxPolicy()],
                refused=[],
            )
        )
    with pytest.raises(ValueError, match="at least one"):
        check_policy_validator(PolicyValidatorCheck(AdmitsAll(), admitted=[], refused=[]))
    with pytest.raises(TypeError):
        check_policy_validator(
            PolicyValidatorCheck(object(), admitted=[SandboxPolicy()], refused=[])
        )


def test_sandbox_validators_refuse_before_backend_work() -> None:
    class Broken(PolicyValidator):
        def validate(self, policy: SandboxPolicy) -> None:
            raise RuntimeError("validator bug")

    async def check() -> None:
        backend = FakeBackend(FakeSession())
        baseline = BaselinePolicyValidator(BaselinePolicyConfiguration(max_execution_timeout=10))
        async with Sandbox(
            SandboxConfiguration(backend=backend, policy_validators=[baseline])
        ) as sandbox:
            with pytest.raises(SandboxCapabilityError, match="baseline"):
                await sandbox.create(
                    SandboxCreateRequest(policy=SandboxPolicy(execution_timeout=30))
                )
            assert not backend.preparing.is_set()
            instance = await sandbox.create(
                SandboxCreateRequest(policy=SandboxPolicy(execution_timeout=5))
            )
            await instance.close()
        async with Sandbox(
            SandboxConfiguration(backend=FakeBackend(FakeSession()), policy_validators=(Broken(),))
        ) as s:
            with pytest.raises(SandboxCapabilityError, match="Broken failed") as raised:
                await s.create(SandboxCreateRequest())
            assert isinstance(raised.value.__cause__, RuntimeError)

    asyncio.run(check())


def test_admitting_validators_cannot_bypass_backend_refusal() -> None:
    class AdmitsAll(PolicyValidator):
        def validate(self, policy: SandboxPolicy) -> bool:  # pyrefly: ignore[bad-override]
            return True

    async def check() -> None:
        backend = ReportBackend("strict")
        async with Sandbox(
            SandboxConfiguration(backend=backend, policy_validators=[AdmitsAll()])
        ) as sandbox:
            with pytest.raises(SandboxCapabilityError, match="enforces nothing"):
                await sandbox.create(SandboxCreateRequest())

    asyncio.run(check())


@pytest.mark.parametrize("validators", ["baseline", [object()], 3])
def test_sandbox_validator_argument_types(validators: object) -> None:
    with pytest.raises(TypeError, match="policy_validators"):
        Sandbox(
            SandboxConfiguration(
                backend=FakeBackend(FakeSession()),
                policy_validators=validators,  # pyrefly: ignore[bad-argument-type]
            )
        )


# Resolution


def test_select_backend_picks_the_first_satisfying_candidate() -> None:
    policy = SandboxPolicy(memory_bytes=1024**2, required_capabilities=(Capability.MEMORY_LIMIT,))
    weak = ReportBackend("weak", Capability.PROCESS_ISOLATION)
    missing = ReportBackend("missing", Capability.MEMORY_LIMIT, available=False)
    broken = ReportBackend("broken", fail=True)
    first = ReportBackend("first", Capability.MEMORY_LIMIT)
    second = ReportBackend("second", Capability.MEMORY_LIMIT, Capability.PAUSE)

    async def check() -> None:
        candidates = [weak, missing, broken, first, second]
        assert await select_backend(BackendSelectionRequest(policy, candidates)) is first
        assert all(backend.discovered == 1 for backend in candidates)
        preferred = CapabilityResolver(CapabilityResolverConfiguration(prefer=[Capability.PAUSE]))
        assert (
            await select_backend(BackendSelectionRequest(policy, candidates, resolver=preferred))
            is second
        )
        with pytest.raises(SandboxCapabilityError) as raised:
            await select_backend(BackendSelectionRequest(policy, [weak, missing, broken]))
        message = str(raised.value)
        assert "#1 weak: memory_limit is unsupported" in message
        assert "#2 missing: unavailable: not installed" in message
        assert "OSError: engine socket missing" in message

    asyncio.run(check())


def test_resolvers_cannot_return_foreign_backends() -> None:
    stranger = ReportBackend("stranger")

    class Rogue(BackendResolver):
        async def resolve(self, request: ResolutionRequest, /) -> Backend:
            return stranger

    async def check() -> None:
        with pytest.raises(TypeError, match="not one of the candidates"):
            await select_backend(
                BackendSelectionRequest(SandboxPolicy(), [ReportBackend("a")], resolver=Rogue())
            )
        report = await ReportBackend("a").discover()
        with pytest.raises(ConformanceError, match="not offered"):
            await check_backend_resolver(
                BackendResolverCheck(
                    Rogue(), SandboxPolicy(), [Candidate(ReportBackend("a"), report)]
                )
            )
        await check_backend_resolver(
            BackendResolverCheck(
                CapabilityResolver(), SandboxPolicy(), [Candidate(ReportBackend("a"), report)]
            )
        )

    asyncio.run(check())


@pytest.mark.parametrize(
    ("args", "kwargs", "error"),
    [
        ((object(), []), {}, TypeError),
        ((SandboxPolicy(), []), {}, ValueError),
        ((SandboxPolicy(), "backend"), {}, TypeError),
        ((SandboxPolicy(), [object()]), {}, TypeError),
        ((SandboxPolicy(), [ReportBackend("a")]), {"resolver": object()}, TypeError),
    ],
)
def test_select_backend_validates_arguments(
    args: tuple[object, ...], kwargs: dict[str, object], error: type[Exception]
) -> None:
    with pytest.raises(error):
        asyncio.run(select_backend(BackendSelectionRequest(*args, **kwargs)))  # pyrefly: ignore[bad-argument-type]


def test_select_backend_refuses_repeated_candidates() -> None:
    backend = ReportBackend("a")
    with pytest.raises(ValueError, match="repeat"):
        asyncio.run(select_backend(BackendSelectionRequest(SandboxPolicy(), [backend, backend])))
    with pytest.raises(TypeError):
        CapabilityResolver(CapabilityResolverConfiguration(prefer=["pause"]))  # pyrefly: ignore[bad-argument-type]


def test_conformance_checks_take_one_validated_frozen_request(tmp_path: Path) -> None:
    admitted = [SandboxPolicy()]
    check = PolicyValidatorCheck(object(), admitted=admitted)  # pyrefly: ignore[bad-argument-type]
    admitted.append(SandboxPolicy())
    assert check.admitted == (SandboxPolicy(),)
    valid = {"token": "owner"}
    auth = AuthenticatorCheck(object(), valid)  # pyrefly: ignore[bad-argument-type]
    valid["other"] = "owner"
    assert dict(auth.valid) == {"token": "owner"}
    assert "token" not in repr(auth)
    with pytest.raises(TypeError):
        auth.valid["x"] = "y"  # pyrefly: ignore[unsupported-operation]
    assert ArtifactStoreCheck(object(), str(tmp_path)).workdir == tmp_path  # pyrefly: ignore[bad-argument-type]
    with pytest.raises(ValueError, match="at least one"):
        PolicyValidatorCheck(object())  # pyrefly: ignore[bad-argument-type]
    with pytest.raises(ValueError, match="valid token"):
        AuthenticatorCheck(object(), {})  # pyrefly: ignore[bad-argument-type]
    with pytest.raises(TypeError, match="iterable"):
        AuthenticatorCheck(object(), valid, "token")  # pyrefly: ignore[bad-argument-type]
    with pytest.raises(ValueError, match="rounds"):
        PlacementStrategyCheck(object(), rounds=0)  # pyrefly: ignore[bad-argument-type]
    with pytest.raises(ValueError, match="sample"):
        RedactorCheck(object(), [])  # pyrefly: ignore[bad-argument-type]
    with pytest.raises(TypeError, match="SandboxPolicy"):
        BackendResolverCheck(object(), object(), [])  # pyrefly: ignore[bad-argument-type]
    with pytest.raises(TypeError, match="key_prefix"):
        ArtifactStoreCheck(object(), tmp_path, key_prefix="")  # pyrefly: ignore[bad-argument-type]
    with pytest.raises(TypeError, match="PolicyValidatorCheck"):
        check_policy_validator(object())  # pyrefly: ignore[bad-argument-type]
