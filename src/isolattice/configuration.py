"""Policy admission validators and configuration providers.

A :class:`PolicyValidator` is an admission check that ``Sandbox.create()`` runs
before any backend work. Validators can only refuse a policy: they receive the
immutable policy, cannot replace it, and the backend still validates and enforces
everything afterwards. A validator is therefore never a way to bypass a backend
refusal.

A :class:`ConfigurationProvider` supplies named policies from configuration the
application owns, such as a TOML file. Parsing is strict: unknown keys, wrong types
and invalid values are refused, and every value goes through the same model
validation as policies built in code.
"""

from __future__ import annotations

import asyncio
import math
import os
import tomllib
from abc import abstractmethod
from collections.abc import Collection, Mapping
from dataclasses import dataclass, fields
from pathlib import Path
from types import MappingProxyType
from typing import Any, ClassVar

from .contracts import ExtensionPoint
from .errors import SandboxCapabilityError
from .models import (
    BindMount,
    Capability,
    EgressRule,
    NetworkAccess,
    ResourceBudget,
    SandboxPolicy,
    TerminationPolicy,
    TransportProtocol,
)

__all__ = [
    "BaselinePolicyConfiguration",
    "BaselinePolicyValidator",
    "ConfigurationProvider",
    "MappingConfigurationProvider",
    "MappingConfigurationProviderConfiguration",
    "PolicyLookupRequest",
    "PolicyValidator",
    "TomlConfigurationProvider",
    "TomlConfigurationProviderConfiguration",
    "policy_from_mapping",
]

MAX_CONFIGURATION_BYTES = 1024 * 1024
MAX_POLICY_NAME = 128


class PolicyValidator(ExtensionPoint):
    """An admission check run by ``Sandbox.create()`` before any backend work.

    ``validate()`` must be fast, side-effect free and must not block: it runs on the
    event loop. Raise ``SandboxCapabilityError`` to refuse; any other exception also
    refuses the policy, wrapped in ``SandboxCapabilityError``. A return value is
    ignored, so a validator cannot accept on a backend's behalf or alter the policy.
    """

    @abstractmethod
    def validate(self, policy: SandboxPolicy) -> None:
        """Raise ``SandboxCapabilityError`` when ``policy`` is not admissible."""


@dataclass(frozen=True, slots=True)
class BaselinePolicyConfiguration:
    """An organization-wide baseline enforced by :class:`BaselinePolicyValidator`.

    Attributes:
        required_capabilities: Capabilities every policy must list as required, so
            the backend fails closed when it cannot enforce them.
        allowed_network: Network modes a policy may use; ``None`` allows all.
        max_execution_timeout: Upper bound for ``execution_timeout`` in seconds.
        max_memory_bytes: Every policy must set ``memory_bytes`` no larger than this.
        require_read_only_root: Refuse policies with a writable root filesystem.
    """

    required_capabilities: Collection[Capability] = frozenset()
    allowed_network: Collection[NetworkAccess] | None = None
    max_execution_timeout: float | None = None
    max_memory_bytes: int | None = None
    require_read_only_root: bool = False

    def __post_init__(self) -> None:
        required = self.required_capabilities
        if isinstance(required, (str, bytes)) or not isinstance(required, Collection):
            raise TypeError("required_capabilities must contain Capability values")
        if not all(isinstance(item, Capability) for item in required):
            raise TypeError("required_capabilities must contain Capability values")
        network = self.allowed_network
        if network is not None and (
            isinstance(network, (str, bytes))
            or not isinstance(network, Collection)
            or not network
            or not all(isinstance(item, NetworkAccess) for item in network)
        ):
            raise TypeError("allowed_network must be a nonempty collection of NetworkAccess")
        timeout = self.max_execution_timeout
        if timeout is not None and (
            isinstance(timeout, bool)
            or not isinstance(timeout, (int, float))
            or not math.isfinite(timeout)
            or timeout <= 0
        ):
            raise ValueError("max_execution_timeout must be a finite positive number")
        memory = self.max_memory_bytes
        if memory is not None and (type(memory) is not int or memory <= 0):
            raise ValueError("max_memory_bytes must be a positive integer")
        if type(self.require_read_only_root) is not bool:
            raise TypeError("require_read_only_root must be a bool")
        object.__setattr__(self, "required_capabilities", frozenset(required))
        if network is not None:
            object.__setattr__(self, "allowed_network", frozenset(network))


class BaselinePolicyValidator(PolicyValidator):
    """Refuse policies weaker than an organization-wide baseline.

    Args:
        configuration: The baseline; see :class:`BaselinePolicyConfiguration`.
    """

    def __init__(self, configuration: BaselinePolicyConfiguration, /) -> None:
        if not isinstance(configuration, BaselinePolicyConfiguration):
            raise TypeError("configuration must be a BaselinePolicyConfiguration")
        network = configuration.allowed_network
        self._required = frozenset(configuration.required_capabilities)
        self._network = None if network is None else frozenset(network)
        self._timeout = configuration.max_execution_timeout
        self._memory = configuration.max_memory_bytes
        self._read_only = configuration.require_read_only_root

    def validate(self, policy: SandboxPolicy) -> None:
        """Refuse ``policy`` with every baseline violation listed."""
        problems: list[str] = []
        missing = sorted(item.value for item in self._required - set(policy.required_capabilities))
        if missing:
            problems.append(f"must require {', '.join(missing)}")
        if self._network is not None and policy.network not in self._network:
            problems.append(f"network {policy.network.value} is not allowed")
        if self._timeout is not None and policy.execution_timeout > self._timeout:
            problems.append(f"execution_timeout exceeds {self._timeout:g} seconds")
        if self._memory is not None and (
            policy.memory_bytes is None or policy.memory_bytes > self._memory
        ):
            problems.append(f"memory_bytes must be set to at most {self._memory}")
        if self._read_only and not policy.read_only_root:
            problems.append("the root filesystem must be read-only")
        if problems:
            raise SandboxCapabilityError("policy violates the baseline: " + "; ".join(problems))


def run_validators(validators: tuple[PolicyValidator, ...], policy: SandboxPolicy) -> None:
    """Run admission validators in order; any failure refuses the policy."""
    for validator in validators:
        try:
            validator.validate(policy)
        except SandboxCapabilityError:
            raise
        except Exception as error:
            raise SandboxCapabilityError(
                f"policy validator {type(validator).__name__} failed; the policy is refused"
            ) from error


def _table(value: object, name: str) -> Mapping[str, object]:
    if not isinstance(value, Mapping) or not all(isinstance(key, str) for key in value):
        raise TypeError(f"{name} must be a table with string keys")
    return value


def _strict(cls: type, value: object, name: str) -> dict[str, Any]:
    table = _table(value, name)
    allowed = {item.name for item in fields(cls)}
    unknown = sorted(set(table) - allowed)
    if unknown:
        raise ValueError(f"{name} has unknown keys: {', '.join(unknown)}")
    return dict(table)


def _sequence(value: object, name: str) -> tuple[object, ...]:
    if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple)):
        raise TypeError(f"{name} must be an array")
    return tuple(value)


def _enum[E: (NetworkAccess, Capability, TransportProtocol)](
    kind: type[E], value: object, name: str
) -> E:
    if not isinstance(value, str):
        raise TypeError(f"{name} must be a string")
    try:
        return kind(value)
    except ValueError as error:
        choices = ", ".join(item.value for item in kind)
        raise ValueError(f"{name} must be one of: {choices}") from error


def policy_from_mapping(data: Mapping[str, object]) -> SandboxPolicy:
    """Build a ``SandboxPolicy`` from plain configuration data, refusing unknown keys.

    Enumerations are their string values, ``egress_allowlist`` is an array of
    ``{cidr, ports, protocol}`` tables, ``mounts`` is an array of
    ``{source, target, read_only, executable}`` tables, and ``instance_budget`` and
    ``termination`` are tables of their model fields.
    """
    values = _strict(SandboxPolicy, data, "policy")
    if "network" in values:
        values["network"] = _enum(NetworkAccess, values["network"], "network")
    if "required_capabilities" in values:
        values["required_capabilities"] = tuple(
            _enum(Capability, item, "required_capabilities")
            for item in _sequence(values["required_capabilities"], "required_capabilities")
        )
    if "egress_allowlist" in values:
        rules = []
        for item in _sequence(values["egress_allowlist"], "egress_allowlist"):
            rule = _strict(EgressRule, item, "egress_allowlist entry")
            if "ports" in rule:
                rule["ports"] = _sequence(rule["ports"], "ports")
            if "protocol" in rule:
                rule["protocol"] = _enum(TransportProtocol, rule["protocol"], "protocol")
            rules.append(EgressRule(**rule))
        values["egress_allowlist"] = tuple(rules)
    if "mounts" in values:
        values["mounts"] = tuple(
            BindMount(**_strict(BindMount, item, "mounts entry"))
            for item in _sequence(values["mounts"], "mounts")
        )
    if "instance_budget" in values:
        values["instance_budget"] = ResourceBudget(
            **_strict(ResourceBudget, values["instance_budget"], "instance_budget")
        )
    if "termination" in values:
        values["termination"] = TerminationPolicy(
            **_strict(TerminationPolicy, values["termination"], "termination")
        )
    return SandboxPolicy(**values)


def _check_name(name: object) -> str:
    if not isinstance(name, str) or not 1 <= len(name) <= MAX_POLICY_NAME:
        raise ValueError(f"policy names must be 1 to {MAX_POLICY_NAME} characters")
    return name


@dataclass(frozen=True, slots=True)
class PolicyLookupRequest:
    """The named policy to read from a :class:`ConfigurationProvider`.

    Attributes:
        name: The policy name, 1 to ``MAX_POLICY_NAME`` characters.
    """

    name: str

    def __post_init__(self) -> None:
        if not isinstance(self.name, str):
            raise TypeError("name must be a string")
        _check_name(self.name)


def _lookup(request: object) -> str:
    if not isinstance(request, PolicyLookupRequest):
        raise TypeError("request must be a PolicyLookupRequest")
    return request.name


class ConfigurationProvider(ExtensionPoint):
    """A source of named sandbox policies owned by the application."""

    contract_version: ClassVar[int] = 3

    @abstractmethod
    async def policy(self, request: PolicyLookupRequest, /) -> SandboxPolicy:
        """Return the requested policy, or raise ``KeyError`` when it is not defined.

        Implementations must raise ``TypeError`` when ``request`` is not a
        :class:`PolicyLookupRequest`.
        """

    @abstractmethod
    async def names(self) -> tuple[str, ...]:
        """Return the defined policy names in a stable order."""


@dataclass(frozen=True, slots=True)
class MappingConfigurationProviderConfiguration:
    """The named policies served by :class:`MappingConfigurationProvider`.

    Attributes:
        policies: Policy names mapped to policies; copied into a read-only mapping.

    Raises:
        TypeError: If ``policies`` is not a mapping of names to ``SandboxPolicy``.
        ValueError: If a policy name is invalid.
    """

    policies: Mapping[str, SandboxPolicy]

    def __post_init__(self) -> None:
        if not isinstance(self.policies, Mapping):
            raise TypeError("policies must be a mapping")
        checked: dict[str, SandboxPolicy] = {}
        for name, policy in self.policies.items():
            if not isinstance(policy, SandboxPolicy):
                raise TypeError("policies must map names to SandboxPolicy")
            checked[_check_name(name)] = policy
        object.__setattr__(self, "policies", MappingProxyType(checked))


class MappingConfigurationProvider(ConfigurationProvider):
    """Named policies held in memory, built in code or parsed elsewhere."""

    def __init__(self, configuration: MappingConfigurationProviderConfiguration, /) -> None:
        if not isinstance(configuration, MappingConfigurationProviderConfiguration):
            raise TypeError("configuration must be a MappingConfigurationProviderConfiguration")
        self._policies = configuration.policies

    async def policy(self, request: PolicyLookupRequest, /) -> SandboxPolicy:
        """Return the requested policy."""
        name = _lookup(request)
        try:
            return self._policies[name]
        except KeyError:
            raise KeyError(name) from None

    async def names(self) -> tuple[str, ...]:
        """Return the policy names, sorted."""
        return tuple(sorted(self._policies))


@dataclass(frozen=True, slots=True)
class TomlConfigurationProviderConfiguration:
    """The TOML file read by :class:`TomlConfigurationProvider`.

    Attributes:
        path: The TOML file; normalized to a :class:`~pathlib.Path`.
        max_bytes: Refuse files larger than this many bytes.
    """

    path: str | os.PathLike[str]
    max_bytes: int = MAX_CONFIGURATION_BYTES

    def __post_init__(self) -> None:
        if not isinstance(self.path, (str, os.PathLike)):
            raise TypeError("path must be a path")
        if type(self.max_bytes) is not int or self.max_bytes <= 0:
            raise ValueError("max_bytes must be a positive integer")
        object.__setattr__(self, "path", Path(self.path))


class TomlConfigurationProvider(ConfigurationProvider):
    """Named policies under ``[policies.<name>]`` tables in a TOML file.

    The file is read off the event loop on every call, so edits apply to later
    calls, and it is refused when larger than ``max_bytes``. Every table is parsed
    with :func:`policy_from_mapping`, so one invalid policy makes the whole file
    invalid instead of silently skipping it.
    """

    def __init__(self, configuration: TomlConfigurationProviderConfiguration, /) -> None:
        if not isinstance(configuration, TomlConfigurationProviderConfiguration):
            raise TypeError("configuration must be a TomlConfigurationProviderConfiguration")
        self._path = Path(configuration.path)
        self._max_bytes = configuration.max_bytes

    def _read(self) -> dict[str, SandboxPolicy]:
        with self._path.open("rb") as handle:
            data = handle.read(self._max_bytes + 1)
        if len(data) > self._max_bytes:
            raise ValueError(f"{self._path} is larger than {self._max_bytes} bytes")
        document = tomllib.loads(data.decode("utf-8"))
        unknown = sorted(set(document) - {"policies"})
        if unknown:
            raise ValueError(f"{self._path} has unknown top-level keys: {', '.join(unknown)}")
        tables = _table(document.get("policies", {}), "policies")
        return {
            _check_name(name): policy_from_mapping(_table(table, f"policies.{name}"))
            for name, table in tables.items()
        }

    async def _load(self) -> dict[str, SandboxPolicy]:
        return await asyncio.to_thread(self._read)

    async def policy(self, request: PolicyLookupRequest, /) -> SandboxPolicy:
        """Read the file and return the requested policy."""
        name = _lookup(request)
        policies = await self._load()
        try:
            return policies[name]
        except KeyError:
            raise KeyError(name) from None

    async def names(self) -> tuple[str, ...]:
        """Read the file and return its policy names, sorted."""
        return tuple(sorted(await self._load()))
