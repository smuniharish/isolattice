"""Public API contract: one input object per operation, documented exports."""

from __future__ import annotations

import ast
import dataclasses
import enum
import importlib
import inspect
import re
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from types import ModuleType

ROOT = Path(__file__).resolve().parents[2]
SPECIFICATION = ROOT / "docs" / "architecture" / "03-public-api-specification.md"
SOURCE = ROOT / "src" / "isolattice"
MODULES = (
    "isolattice",
    "isolattice.testing",
    "isolattice.remote",
    "isolattice.otel",
    "isolattice.signing",
)

# Each entry is constructed only by the runtime and is never an application entry
# point, so its internal wiring is not a business input surface.
ALLOWED = {
    "isolattice.ExecutionHandle.__init__": "created by SandboxInstance.start()/restore()",
    "isolattice.SandboxInstance.__init__": "created by Sandbox.create() and SandboxPool",
}


def _module(name: str) -> ModuleType:
    try:
        return importlib.import_module(name)
    except ImportError as error:
        pytest.skip(f"{name} needs its optional extra: {error}")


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
def test_public_operations_take_at_most_one_input_object(module_name: str) -> None:
    violations = []
    for qualified, function, bound in _callables(_module(module_name)):
        parameters = list(inspect.signature(function).parameters.values())[1 if bound else 0 :]
        variadic = [p.name for p in parameters if p.kind in (p.VAR_POSITIONAL, p.VAR_KEYWORD)]
        if (len(parameters) > 1 or variadic) and qualified not in ALLOWED:
            violations.append(f"{qualified}{inspect.signature(function)}")
    assert not violations, "multi-input public operations:\n" + "\n".join(violations)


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


def test_allowlist_names_existing_multi_input_operations() -> None:
    found = {
        qualified
        for qualified, function, bound in _callables(_module("isolattice"))
        if len(inspect.signature(function).parameters) - bound > 1
    }
    assert set(ALLOWED) <= found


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
