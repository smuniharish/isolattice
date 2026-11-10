"""Tests for script request constructors and explicit environment inheritance."""

from __future__ import annotations

import pytest
from hypothesis import given
from hypothesis import strategies as st

from isolattice import ExecutionRequest, inherit_environment


def test_shell_request_passes_arguments_as_positional_parameters() -> None:
    request = ExecutionRequest.shell(
        'printf "%s\\n" "$@"', "a b", "$(id)", environment={"A": "1"}, cwd="/tmp", timeout=5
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
        "import sys; print(sys.argv)", "x", interpreter="/usr/bin/python3"
    )

    assert request.argv == ("/usr/bin/python3", "-I", "-c", "import sys; print(sys.argv)", "x")
    assert dict(request.environment) == {}


def test_custom_shell_and_stdin() -> None:
    request = ExecutionRequest.shell("cat", interpreter="/bin/bash", stdin=b"data")

    assert request.argv[:2] == ("/bin/bash", "-c")
    assert request.stdin == b"data"


@pytest.mark.parametrize("factory", [ExecutionRequest.shell, ExecutionRequest.python])
@pytest.mark.parametrize(
    ("source", "error"), [("", ValueError), ("  \n", ValueError), (b"x", TypeError)]
)
def test_script_source_must_be_nonempty_text(
    factory: object, source: object, error: type[Exception]
) -> None:
    with pytest.raises(error, match="script source"):
        factory(source)  # type: ignore[operator]


def test_script_requests_reuse_request_validation() -> None:
    with pytest.raises(ValueError, match="NUL"):
        ExecutionRequest.shell("echo", "bad\0arg")
    with pytest.raises(ValueError, match="cwd"):
        ExecutionRequest.python("pass", cwd="relative")
    with pytest.raises(ValueError, match="executable"):
        ExecutionRequest.shell("echo", interpreter="-sh")


@given(st.lists(st.text(alphabet=st.characters(exclude_characters="\0"), max_size=20), max_size=5))
def test_shell_arguments_are_never_merged_into_the_script(arguments: list[str]) -> None:
    request = ExecutionRequest.shell("true", *arguments)

    assert request.argv[4:] == tuple(arguments)
    assert request.argv[2] == "true"


def test_inherit_environment_copies_only_named_variables() -> None:
    source = {"LANG": "C.UTF-8", "TZ": "UTC", "SECRET_TOKEN": "s3cr3t"}

    assert inherit_environment("LANG", "TZ", source=source) == {"LANG": "C.UTF-8", "TZ": "UTC"}
    assert inherit_environment("LANG", "MISSING", source=source, required=False) == {
        "LANG": "C.UTF-8"
    }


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
        inherit_environment(*names, source={"A": "1"}, **kwargs)  # type: ignore[arg-type]


def test_inherit_environment_requires_a_mapping() -> None:
    with pytest.raises(TypeError, match="mapping"):
        inherit_environment("A", source=[("A", "1")])  # type: ignore[arg-type]
