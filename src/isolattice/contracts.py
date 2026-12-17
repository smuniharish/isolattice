"""Versioned extension contracts and explicit, allowlisted plugin loading.

Every Isolattice extension point derives from :class:`ExtensionPoint`. Each one
publishes the ``contract_version`` it implements. An implementation may declare
the version it was written against by setting ``contract_version`` in its own
class body; a declaration that does not match its extension point raises
``TypeError`` when the class is defined, so an incompatible plugin fails before
any instance exists. Implementations that do not declare a version inherit the
current one.

:func:`load_trusted_plugin` imports a class named by a ``"module:QualifiedName"``
reference only when the caller lists that exact reference as trusted. There is no
registry, entry-point scan or implicit discovery; the loaded class runs with the
caller's privileges, so only list code you trust.
"""

from __future__ import annotations

import importlib
import inspect
import re
from abc import ABC
from collections.abc import Collection
from dataclasses import dataclass
from typing import ClassVar

CONTRACT_VERSION = 2
"""The default contract version; ``Backend`` and ``BackendSession`` publish version 4."""

_REFERENCE = re.compile(
    r"^[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)*:[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)*$"
)


def _roots(cls: type) -> list[type[ExtensionPoint]]:
    return [
        base
        for base in cls.__mro__
        if isinstance(base, type)
        and issubclass(base, ExtensionPoint)
        and ExtensionPoint in base.__bases__
    ]


class ExtensionPoint(ABC):  # noqa: B024 - a marker base; extension points add abstract methods
    """Base class of every versioned Isolattice extension point.

    Subclass a concrete extension point such as ``Backend`` or ``EventSink``, not
    this class. To pin an implementation to the contract it was written for, set
    ``contract_version`` in its class body; an incompatible pin raises
    ``TypeError`` at class definition.
    """

    contract_version: ClassVar[int] = CONTRACT_VERSION

    def __init_subclass__(cls, **kwargs: object) -> None:
        super().__init_subclass__(**kwargs)
        if "contract_version" not in cls.__dict__:
            return
        declared = cls.__dict__["contract_version"]
        if type(declared) is not int or declared < 1:
            raise TypeError(f"{cls.__qualname__}.contract_version must be a positive int")
        if ExtensionPoint in cls.__bases__:
            return
        for root in _roots(cls):
            if root is cls:
                continue
            if declared != root.contract_version:
                raise TypeError(
                    f"{cls.__qualname__} targets {root.__name__} contract {declared}, but "
                    f"this Isolattice provides contract {root.contract_version}"
                )


def extension_points(implementation: type | object) -> tuple[type[ExtensionPoint], ...]:
    """Return the extension points an implementation class or instance implements."""
    cls = implementation if isinstance(implementation, type) else type(implementation)
    return tuple(root for root in _roots(cls) if root is not cls)


@dataclass(frozen=True, slots=True)
class PluginLoadRequest[T]:
    """An explicitly trusted extension-point implementation to import.

    Attributes:
        reference: ``"package.module:QualifiedName"`` naming a concrete class.
        base: The extension point the class must implement, such as ``Backend``.
        trusted: The exact references the caller trusts; anything else is refused
            before any import happens. Normalized to a frozenset.
    """

    reference: str
    base: type[T]
    trusted: Collection[str]

    def __post_init__(self) -> None:
        if not isinstance(self.reference, str) or not _REFERENCE.fullmatch(self.reference):
            raise ValueError("plugin reference must look like 'package.module:QualifiedName'")
        if isinstance(self.trusted, str) or not isinstance(self.trusted, Collection):
            raise TypeError("trusted must be a collection of plugin references")
        if not all(isinstance(item, str) for item in self.trusted):
            raise TypeError("trusted must contain plugin reference strings")
        if not isinstance(self.base, type) or ExtensionPoint not in self.base.__mro__:
            raise TypeError("base must be an Isolattice extension point class")
        object.__setattr__(self, "trusted", frozenset(self.trusted))


def load_trusted_plugin[T](request: PluginLoadRequest[T], /) -> type[T]:
    """Import an explicitly trusted implementation class of an extension point.

    Returns:
        The class; the caller constructs and injects it explicitly.

    Raises:
        PermissionError: The reference is not listed in ``request.trusted``.
        TypeError: ``request`` is not a :class:`PluginLoadRequest`, or the object is
            not a concrete subclass of ``request.base``.
        ImportError: The module or attribute cannot be imported.
    """
    if not isinstance(request, PluginLoadRequest):
        raise TypeError("request must be a PluginLoadRequest")
    reference, base = request.reference, request.base
    if reference not in request.trusted:
        raise PermissionError(f"plugin {reference!r} is not in the trusted allowlist")
    module_name, _, qualified = reference.partition(":")
    target: object = importlib.import_module(module_name)
    for part in qualified.split("."):
        try:
            target = getattr(target, part)
        except AttributeError as error:
            raise ImportError(f"{reference!r} does not name an importable object") from error
    if not isinstance(target, type) or not issubclass(target, base):
        raise TypeError(f"{reference!r} is not a subclass of {base.__name__}")
    if inspect.isabstract(target):
        raise TypeError(f"{reference!r} is abstract and cannot be constructed")
    return target
