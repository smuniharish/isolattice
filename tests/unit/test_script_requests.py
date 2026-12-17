"""Tests for script request constructors and explicit environment inheritance."""

from __future__ import annotations

from dataclasses import FrozenInstanceError
from inspect import Parameter, isfunction, signature
from typing import TYPE_CHECKING

import pytest
from hypothesis import given
from hypothesis import strategies as st

import isolattice
from isolattice import (
    CheckpointRequest,
    CheckpointRestoreRequest,
    EnvironmentInheritanceRequest,
    ExecutionHandle,
    ExecutionRequest,
    PythonExecutionRequest,
    Sandbox,
    SandboxCreateRequest,
    SandboxInstance,
    SandboxPool,
    ShellExecutionRequest,
    SupervisedExecutionRequest,
    inherit_environment,
    run_supervised,
)

if TYPE_CHECKING:
    from collections.abc import Callable


@pytest.mark.parametrize(
    "request_model",
    [
        SandboxCreateRequest,
        ShellExecutionRequest,
        PythonExecutionRequest,
        CheckpointRequest,
        CheckpointRestoreRequest,
        SupervisedExecutionRequest,
        EnvironmentInheritanceRequest,
    ],
)
def test_request_models_are_public_exports(request_model: type) -> None:
    assert request_model.__name__ in isolattice.__all__
    assert getattr(isolattice, request_model.__name__) is request_model


@pytest.mark.parametrize("owner", [Sandbox, SandboxInstance, ExecutionHandle, SandboxPool])
def test_runtime_facade_methods_do_not_take_independent_inputs(owner: type) -> None:
    for name, method in vars(owner).items():
        if name.startswith("_") or not isfunction(method):
            continue
        parameters = tuple(signature(method).parameters.values())[1:]
        assert len(parameters) <= 1, f"{owner.__name__}.{name} takes multiple inputs"
        for parameter in parameters:
            assert parameter.kind not in (Parameter.VAR_POSITIONAL, Parameter.VAR_KEYWORD)
            assert parameter.annotation is not Parameter.empty


@pytest.mark.parametrize(
    ("operation", "receiver", "request_model"),
    [
        (Sandbox.create, "self", SandboxCreateRequest),
        (ExecutionRequest.shell, None, ShellExecutionRequest),
        (ExecutionRequest.python, None, PythonExecutionRequest),
        (ExecutionHandle.checkpoint, "self", CheckpointRequest),
        (SandboxInstance.restore, "self", CheckpointRestoreRequest),
        (run_supervised, None, SupervisedExecutionRequest),
        (inherit_environment, None, EnvironmentInheritanceRequest),
    ],
)
def test_operations_require_one_typed_request(
    operation: Callable[..., object], receiver: str | None, request_model: type
) -> None:
    contract = signature(operation, eval_str=True)
    parameters = dict(contract.parameters)
    if receiver is not None:
        parameters.pop(receiver)
    assert tuple(parameters) == ("request",)
    request = parameters["request"]
    assert request.kind is Parameter.POSITIONAL_OR_KEYWORD
    assert request.default is Parameter.empty
    assert request.annotation is request_model


def test_creation_request_rejects_bad_policy_and_nonportable_keys() -> None:
    with pytest.raises(TypeError, match="policy"):
        SandboxCreateRequest(policy="not a policy")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="artifact key"):
        SandboxCreateRequest(workspace_snapshot="../outside")
    with pytest.raises(TypeError, match="artifact key"):
        SandboxCreateRequest(container_snapshot=42)  # type: ignore[arg-type]


def test_checkpoint_requests_validate_keys_and_timeout() -> None:
    with pytest.raises(ValueError, match="artifact key"):
        CheckpointRequest("bad/../key")
    with pytest.raises(ValueError, match="timeout"):
        CheckpointRestoreRequest("good", timeout=0)


def test_shell_request_passes_arguments_as_positional_parameters() -> None:
    request = ExecutionRequest.shell(
        ShellExecutionRequest(
            'printf "%s\\n" "$@"',
            args=("a b", "$(id)"),
            environment={"A": "1"},
            cwd="/tmp",
            timeout=5,
        )
    )

    assert request.argv == (
        "/bin/sh",
        "-c",
        'printf "%s\\n" "$@"',
        "isolattice-script",
        "a b",
        "$(id)",
    )
    assert dict(request.environment) == {"A": "1"}
    assert (request.cwd, request.timeout, request.stdin) == ("/tmp", 5, None)


def test_python_request_runs_in_isolated_mode() -> None:
    request = ExecutionRequest.python(
        PythonExecutionRequest(
            "import sys; print(sys.argv)", args=("x",), interpreter="/usr/bin/python3"
        )
    )

    assert request.argv == ("/usr/bin/python3", "-I", "-c", "import sys; print(sys.argv)", "x")
    assert dict(request.environment) == {}


def test_custom_shell_and_stdin() -> None:
    request = ExecutionRequest.shell(
        ShellExecutionRequest("cat", interpreter="/bin/bash", stdin=b"data")
    )

    assert request.argv[:2] == ("/bin/bash", "-c")
    assert request.stdin == b"data"


@pytest.mark.parametrize("factory", [ShellExecutionRequest, PythonExecutionRequest])
@pytest.mark.parametrize(
    ("source", "error"),
    [("", ValueError), ("  \n", ValueError), ("x\0", ValueError), (b"x", TypeError)],
)
def test_script_source_must_be_nonempty_text(
    factory: object, source: object, error: type[Exception]
) -> None:
    with pytest.raises(error, match="script source"):
        factory(source)  # type: ignore[operator]


def test_script_requests_reuse_request_validation() -> None:
    with pytest.raises(ValueError, match="NUL"):
        ShellExecutionRequest("echo", args=("bad\0arg",))
    with pytest.raises(ValueError, match="cwd"):
        PythonExecutionRequest("pass", cwd="relative")
    with pytest.raises(ValueError, match="executable"):
        ShellExecutionRequest("echo", interpreter="-sh")
    with pytest.raises(TypeError, match="environment"):
        PythonExecutionRequest("pass", environment={"A": 1})  # type: ignore[dict-item]
    with pytest.raises(ValueError, match="timeout"):
        PythonExecutionRequest("pass", timeout=float("inf"))


def test_inline_request_copies_input_and_is_frozen() -> None:
    env = {"LANG": "C"}
    args = ["original"]
    request = ShellExecutionRequest("echo", args=args, environment=env)  # type: ignore[arg-type]
    args[0] = "changed"
    env["LANG"] = "other"

    assert request.args == ("original",)
    assert dict(request.environment) == {"LANG": "C"}
    with pytest.raises(TypeError):
        request.environment["LANG"] = "other"  # type: ignore[index]
    with pytest.raises(FrozenInstanceError):
        request.script = "other"  # type: ignore[misc]


@given(st.lists(st.text(alphabet=st.characters(exclude_characters="\0"), max_size=20), max_size=5))
def test_shell_arguments_are_never_merged_into_the_script(arguments: list[str]) -> None:
    request = ExecutionRequest.shell(ShellExecutionRequest("true", args=tuple(arguments)))

    assert request.argv[4:] == tuple(arguments)
    assert request.argv[2] == "true"


def test_inherit_environment_copies_only_named_variables() -> None:
    source = {"LANG": "C.UTF-8", "TZ": "UTC", "SECRET_TOKEN": "s3cr3t"}

    request = EnvironmentInheritanceRequest(("LANG", "TZ"), source)
    source["LANG"] = "changed"
    assert inherit_environment(request) == {"LANG": "C.UTF-8", "TZ": "UTC"}
    assert inherit_environment(
        EnvironmentInheritanceRequest(("LANG", "MISSING"), source, required=False)
    ) == {"LANG": "changed"}


@pytest.mark.parametrize(
    ("names", "kwargs", "error", "match"),
    [
        (("MISSING",), {}, ValueError, "required variable MISSING"),
        ((), {}, ValueError, "at least one"),
        (("A", "A"), {}, ValueError, "repeat"),
        (("A*",), {}, ValueError, "identifier"),
        (("A",), {"required": 1}, TypeError, "required"),
    ],
)
def test_inherit_environment_rejects_ambiguous_requests(
    names: tuple[str, ...], kwargs: dict[str, object], error: type[Exception], match: str
) -> None:
    with pytest.raises(error, match=match):
        EnvironmentInheritanceRequest(names, {"A": "1"}, **kwargs)  # type: ignore[arg-type]


def test_inherit_environment_requires_a_mapping() -> None:
    with pytest.raises(TypeError, match="mapping"):
        EnvironmentInheritanceRequest(("A",), [("A", "1")])  # type: ignore[arg-type]
