"""Public API contract: one validated input model per operation, documented exports."""

from __future__ import annotations

import ast
import collections.abc
import dataclasses
import enum
import importlib
import inspect
import os
import re
import types
import typing
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from types import ModuleType

ROOT = Path(__file__).resolve().parents[2]
API_REFERENCE = ROOT / "docs" / "api"
SPECIFICATION = ROOT / "docs" / "architecture" / "03-public-api-specification.md"
SOURCE = ROOT / "src" / "isolattice"
MODULES = (
    "isolattice",
    "isolattice.testing",
    "isolattice.remote",
    "isolattice.otel",
    "isolattice.signing",
)

# Every exception names why its input is not a business request. Nothing else may
# take a scalar, mapping, collection or undocumented object.
ALLOWED = {
    "isolattice.ExecutionHandle.__init__": "runtime-created by SandboxInstance.start()/restore()",
    "isolattice.SandboxInstance.__init__": "runtime-created by Sandbox.create() and SandboxPool",
    "isolattice.validate_artifact_key": "validates one untrusted key; wrapping it adds nothing",
    "isolattice.policy_from_mapping": "parses an untrusted decoded document into a policy",
    "isolattice.ArtifactManifest.from_json": "parses untrusted serialized manifest bytes",
    "isolattice.extension_points": "introspects an arbitrary implementation class or object",
    "isolattice.BackendReport.age": "pure read-only computation on an immutable report",
    "isolattice.RestartPolicy.delay": "pure read-only computation on an immutable policy",
    "isolattice.RestartPolicy.restarts_exit_code": "pure predicate on an immutable policy",
}

# Runtime-produced immutable handles passed back to the operation that consumes
# them. They are identities or results, never caller-assembled business input.
HANDLES = {
    "Boundary": "backend-created workload identity passed back to the same session",
    "ExecutionResult": "runtime-produced immutable result handed to Redactor.redact_result",
}


def _module(name: str) -> ModuleType:
    try:
        return importlib.import_module(name)
    except ImportError as error:
        pytest.skip(f"{name} needs its optional extra: {error}")


def _api_reference() -> set[str]:
    """Return the class and function names rendered by ``::: target`` in docs/api."""
    names: set[str] = set()
    for page in API_REFERENCE.glob("*.md"):
        targets = re.findall(r"^::: ([\w.]+)\s*$", page.read_text(encoding="utf-8"), re.MULTILINE)
        names.update(target.rsplit(".", 1)[-1] for target in targets)
    return names


def _namespace(function: Callable[..., object]) -> dict[str, object]:
    namespace: dict[str, object] = {"os": os, "Path": Path}
    for source in (typing, collections.abc):
        namespace.update({name: getattr(source, name) for name in dir(source)})
    for name in MODULES:
        try:
            module = importlib.import_module(name)
        except ImportError:
            continue
        namespace.update({export: getattr(module, export) for export in module.__all__})
    namespace.update(function.__globals__)
    return namespace


def _input_types(
    function: Callable[..., object], parameter: inspect.Parameter
) -> tuple[object, ...]:
    """Resolve a parameter annotation and drop ``None`` from optional unions."""
    annotation = parameter.annotation
    if isinstance(annotation, str):
        annotation = eval(annotation, _namespace(function))  # noqa: S307 - our own annotations
    if typing.get_origin(annotation) in (typing.Union, types.UnionType):
        return tuple(arg for arg in typing.get_args(annotation) if arg is not type(None))
    return (annotation,)


def _is_input_model(
    candidate: object, documented: set[str], handles: typing.Mapping[str, str] = HANDLES
) -> bool:
    """Whether ``candidate`` is a frozen, self-validating, documented Isolattice model.

    Scalars, collections, mappings, mutable dataclasses, unvalidated dataclasses
    and undocumented classes are all rejected; a generic model such as
    ``PluginLoadRequest[T]`` is judged by its origin class. ``handles`` names the
    runtime-produced identities accepted in addition.
    """
    candidate = typing.get_origin(candidate) or candidate
    if not isinstance(candidate, type) or candidate.__name__ not in documented:
        return False
    if candidate.__module__.split(".")[0] != "isolattice":
        return False
    if candidate.__name__ in handles:
        return True
    return (
        dataclasses.is_dataclass(candidate)
        and candidate.__dataclass_params__.frozen  # type: ignore[attr-defined]
        and "__post_init__" in vars(candidate)
    )


def _violations(
    module: ModuleType,
    documented: set[str],
    allowed: typing.Mapping[str, str],
    handles: typing.Mapping[str, str] = HANDLES,
) -> list[str]:
    """Return every public operation that does not take at most one input model."""
    violations = []
    for qualified, function, bound in _callables(module):
        if qualified in allowed:
            continue
        parameters = list(inspect.signature(function).parameters.values())[1 if bound else 0 :]
        if any(p.kind in (p.VAR_POSITIONAL, p.VAR_KEYWORD) for p in parameters):
            violations.append(f"{qualified}: variadic inputs")
        elif len(parameters) > 1:
            violations.append(f"{qualified}: {len(parameters)} inputs")
        elif parameters:
            try:
                kinds = _input_types(function, parameters[0])
            except Exception as error:
                violations.append(f"{qualified}: unresolvable annotation ({error})")
                continue
            if not kinds or not all(_is_input_model(kind, documented, handles) for kind in kinds):
                violations.append(
                    f"{qualified}: {parameters[0].name}: {parameters[0].annotation} is not a"
                    " documented, validated request or configuration model"
                )
    return violations


def _callables(module: ModuleType) -> Iterator[tuple[str, Callable[..., object], bool]]:
    """Yield each public operation with whether its first parameter is bound."""
    for name in module.__all__:
        value = getattr(module, name)
        if inspect.isclass(value):
            if issubclass(value, (BaseException, enum.Enum)):
                continue
            for attribute, member in vars(value).items():
                if attribute.startswith("_") and attribute != "__init__":
                    continue
                if attribute == "__init__" and dataclasses.is_dataclass(value):
                    continue
                function = (
                    member.__func__ if isinstance(member, classmethod | staticmethod) else member
                )
                if inspect.isfunction(function):
                    bound = not isinstance(member, staticmethod)
                    yield f"{module.__name__}.{name}.{attribute}", function, bound
        elif inspect.isfunction(value):
            yield f"{module.__name__}.{name}", value, False


def _documented() -> dict[str, set[str]]:
    text = SPECIFICATION.read_text(encoding="utf-8")
    exports = text.split("## Exports", 1)[1].split("\n## ", 1)[0]
    root, _, submodules = exports.partition("Submodules export")
    tables = {"isolattice": set()}
    for row in root.splitlines():
        if row.startswith("| ") and not row.startswith(("| Group", "| ---")):
            tables["isolattice"] |= set(re.findall(r"`([A-Za-z_][\w]*)`", row.split("|")[2]))
    for row in submodules.splitlines():
        match = re.match(r"\| `(isolattice\.\w+)`[^|]*\|(.*)\|", row)
        if match:
            tables[match.group(1)] = set(re.findall(r"`([A-Za-z_][\w]*)`", match.group(2)))
    return tables


@pytest.mark.parametrize("module_name", MODULES)
def test_public_operations_take_at_most_one_input_model(module_name: str) -> None:
    violations = _violations(_module(module_name), _api_reference(), ALLOWED)
    assert not violations, "public operations without one input model:\n" + "\n".join(violations)


@pytest.mark.parametrize("module_name", MODULES)
def test_public_operations_are_fully_annotated(module_name: str) -> None:
    missing = []
    for qualified, function, bound in _callables(_module(module_name)):
        signature = inspect.signature(function)
        parameters = list(signature.parameters.values())[1 if bound else 0 :]
        if signature.return_annotation is inspect.Signature.empty or any(
            p.annotation is inspect.Parameter.empty for p in parameters
        ):
            missing.append(qualified)
    assert not missing


def test_allowlist_is_minimal() -> None:
    unexcused = _violations(_module("isolattice"), _api_reference(), {})
    for qualified, reason in ALLOWED.items():
        assert reason.strip(), qualified
        assert any(line.startswith(f"{qualified}:") for line in unexcused), qualified


def test_handles_are_minimal() -> None:
    documented = _api_reference()
    unexcused = [
        line
        for name in MODULES
        if name in ("isolattice",)
        for line in _violations(_module(name), documented, ALLOWED, {})
    ]
    for handle, reason in HANDLES.items():
        assert reason.strip(), handle
        assert any(f": {handle} is not" in line for line in unexcused), handle


def _synthetic(**members: object) -> ModuleType:
    module = types.ModuleType("isolattice.synthetic")
    for name, value in members.items():
        if inspect.isfunction(value) or inspect.isclass(value):
            value.__module__ = module.__name__
        setattr(module, name, value)
    module.__all__ = sorted(members)  # type: ignore[attr-defined]
    return module


@dataclasses.dataclass(frozen=True, slots=True)
class _Request:
    """A documented, validated synthetic request."""

    name: str

    def __post_init__(self) -> None:
        if not isinstance(self.name, str):
            raise TypeError("name must be a string")


@dataclasses.dataclass(slots=True)
class _Mutable:
    name: str

    def __post_init__(self) -> None:
        pass


@dataclasses.dataclass(frozen=True, slots=True)
class _Unvalidated:
    name: str


# Dataclass creation reads the defining module, so relabel the models afterwards.
for _model in (_Request, _Mutable, _Unvalidated):
    _model.__module__ = "isolattice.synthetic"


async def _scalar(name: str, /) -> None: ...
async def _flag(force: bool = False) -> None: ...
async def _mapping(values: dict[str, str], /) -> None: ...
async def _sequence(values: collections.abc.Sequence[str], /) -> None: ...
async def _two(first: _Request, second: _Request, /) -> None: ...
async def _keywords(**options: object) -> None: ...
async def _positional(*requests: _Request) -> None: ...
async def _mutable(request: _Mutable, /) -> None: ...
async def _unvalidated(request: _Unvalidated, /) -> None: ...
async def _accepted(request: _Request, /) -> None: ...
async def _optional(request: _Request | None = None, /) -> None: ...
async def _none() -> None: ...


@pytest.mark.parametrize(
    "operation",
    [_scalar, _flag, _mapping, _sequence, _two, _keywords, _positional, _mutable, _unvalidated],
)
def test_scalar_and_unvalidated_inputs_are_violations(operation: Callable[..., object]) -> None:
    documented = {"_Request", "_Mutable", "_Unvalidated"}
    assert _violations(_synthetic(operation=operation), documented, {}, {})


def test_scalar_method_on_an_exported_class_is_a_violation() -> None:
    class Service:
        async def snapshot(self, key: str) -> None: ...

    assert _violations(_synthetic(Service=Service), {"Service"}, {}, {})


def test_undocumented_request_model_is_a_violation() -> None:
    assert _violations(_synthetic(operation=_accepted), set(), {}, {})


@pytest.mark.parametrize("operation", [_accepted, _optional, _none])
def test_one_documented_validated_model_is_accepted(operation: Callable[..., object]) -> None:
    assert not _violations(_synthetic(operation=operation), {"_Request"}, {}, {})


@pytest.mark.parametrize("module_name", MODULES)
def test_public_models_are_in_the_api_reference(module_name: str) -> None:
    module = _module(module_name)
    documented = _api_reference()
    missing = [
        name
        for name in module.__all__
        if dataclasses.is_dataclass(getattr(module, name)) and name not in documented
    ]
    assert not missing, f"models missing from docs/api: {missing}"


@pytest.mark.parametrize("module_name", MODULES)
def test_specification_lists_exactly_the_exports(module_name: str) -> None:
    module = _module(module_name)
    assert sorted(set(module.__all__)) == sorted(module.__all__)
    assert set(module.__all__) == _documented()[module_name]
    for name in module.__all__:
        assert hasattr(module, name), name


def test_package_has_no_runtime_import_cycles() -> None:
    modules = {}
    for path in SOURCE.rglob("*.py"):
        parts = path.relative_to(SOURCE.parent).with_suffix("").parts
        package = path.name == "__init__.py"
        modules[".".join(parts[:-1] if package else parts)] = (path, package)
    graph: dict[str, set[str]] = {}
    for name, (path, package) in modules.items():
        anchor = name if package else name.rpartition(".")[0]
        dependencies: set[str] = set()
        pending = list(ast.parse(path.read_text(encoding="utf-8")).body)
        while pending:
            node = pending.pop()
            if isinstance(node, ast.If) and "TYPE_CHECKING" in ast.unparse(node.test):
                pending.extend(node.orelse)
                continue
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                continue
            if isinstance(node, ast.ImportFrom):
                base = node.module or ""
                if node.level:
                    prefix = anchor.split(".")[: len(anchor.split(".")) - node.level + 1]
                    base = ".".join([*prefix, base] if base else prefix)
                for alias in node.names:
                    candidate = f"{base}.{alias.name}"
                    dependencies.add(candidate if candidate in modules else base)
            elif isinstance(node, ast.Import):
                dependencies.update(alias.name for alias in node.names)
            for field in ("body", "orelse", "handlers", "finalbody"):
                pending.extend(getattr(node, field, ()))
        graph[name] = {d for d in dependencies if d in modules and d != name}

    state: dict[str, int] = {}

    def visit(name: str, path: tuple[str, ...]) -> None:
        state[name] = 1
        for dependency in sorted(graph[name]):
            if state.get(dependency) == 1:
                pytest.fail("import cycle: " + " -> ".join([*path, name, dependency]))
            if dependency not in state:
                visit(dependency, (*path, name))
        state[name] = 2

    for name in sorted(graph):
        if name not in state:
            visit(name, ())
