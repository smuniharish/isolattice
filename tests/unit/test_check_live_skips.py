import xml.etree.ElementTree as ElementTree
from pathlib import Path

import pytest
from hypothesis import given
from hypothesis import strategies as st

from scripts.check_live_skips import executed, main, unexpected_skips
from scripts.check_live_skips import skipped as skipped_cases


@pytest.fixture(autouse=True)
def _no_step_summary(monkeypatch: pytest.MonkeyPatch) -> None:
    # The CI test job sets GITHUB_STEP_SUMMARY; these tests must not write to it.
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)


REPORT = """<testsuites><testsuite>
<testcase classname="tests.integration.test_a" name="test_runs"/>
<testcase classname="tests.integration.test_a" name="test_rootless_only">
<skipped message="the resource connection is rootful"/></testcase>
<testcase classname="tests.integration.test_b" name="test_examples[podman-x.py]">
<skipped message="missing profile"/></testcase>
</testsuite></testsuites>"""


def test_reports_only_unexpected_skips() -> None:
    report = ElementTree.fromstring(REPORT)  # noqa: S314 - fixed test literal
    assert executed(report) == 1
    assert unexpected_skips(report, ["test_rootless_only"]) == [
        "tests.integration.test_b::test_examples[podman-x.py]"
    ]
    assert unexpected_skips(report, ["test_rootless_only", "test_examples"]) == []


def test_allow_reason_matches_only_that_skip_message() -> None:
    report = ElementTree.fromstring(REPORT)  # noqa: S314 - fixed test literal
    assert unexpected_skips(report, ["test_rootless_only"], ["missing profile"]) == []
    assert unexpected_skips(report, [], ["is rootful"]) == [
        "tests.integration.test_b::test_examples[podman-x.py]"
    ]


def test_main_fails_on_unexpected_skip_or_empty_run(tmp_path: Path) -> None:
    path = tmp_path / "report.xml"
    path.write_text(REPORT, encoding="utf-8")
    assert main([str(path), "--allow", "test_rootless_only"]) == 1
    assert main([str(path), "--allow", "test_rootless_only", "--allow", "test_examples"]) == 0
    assert main([str(path), "--allow-reason", "rootful", "--allow-reason", "profile"]) == 0
    path.write_text(
        '<testsuite><testcase name="test_a"><skipped/></testcase></testsuite>', encoding="utf-8"
    )
    assert main([str(path), "--allow", "test_a"]) == 1


@given(
    st.lists(
        st.tuples(st.from_regex(r"test_[a-z]{1,8}", fullmatch=True), st.booleans()), max_size=12
    )
)
def test_allowing_every_skipped_name_leaves_nothing(cases: list[tuple[str, bool]]) -> None:
    suite = ElementTree.Element("testsuite")
    for name, skipped in cases:
        case = ElementTree.SubElement(suite, "testcase", name=f"{name}[param]")
        if skipped:
            ElementTree.SubElement(case, "skipped")
    skipped_names = {name for name, skipped in cases if skipped}
    assert unexpected_skips(suite, skipped_names) == []
    assert len(unexpected_skips(suite, ())) == len([1 for _, skipped in cases if skipped])
    assert executed(suite) == len([1 for _, skipped in cases if not skipped])


def test_skipped_lists_every_skip_with_its_message() -> None:
    report = ElementTree.fromstring(REPORT)  # noqa: S314 - fixed test literal
    assert skipped_cases(report) == [
        ("tests.integration.test_a::test_rootless_only", "the resource connection is rootful"),
        ("tests.integration.test_b::test_examples[podman-x.py]", "missing profile"),
    ]


def test_step_summary_reports_permitted_and_unexpected_skips(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "report.xml"
    path.write_text(REPORT, encoding="utf-8")
    destination = tmp_path / "summary.md"
    destination.write_text("earlier step\n", encoding="utf-8")
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(destination))
    assert main([str(path), "--allow", "test_rootless_only"]) == 1
    text = destination.read_text(encoding="utf-8")
    assert text.startswith("earlier step\n### Live evidence: `report.xml`")
    assert "Executed: 1" in text
    assert (
        "| `tests.integration.test_a::test_rootless_only` | permitted | "
        "the resource connection is rootful |"
    ) in text
    assert (
        "| `tests.integration.test_b::test_examples[podman-x.py]` | unexpected | missing profile |"
    ) in text


def test_step_summary_is_written_when_nothing_ran(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "report.xml"
    path.write_text("<testsuites><testsuite/></testsuites>", encoding="utf-8")
    destination = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(destination))
    assert main([str(path)]) == 1
    text = destination.read_text(encoding="utf-8")
    assert "Executed: 0" in text
    assert "No test skipped." in text


def test_summary_cells_cannot_break_the_table(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "report.xml"
    path.write_text(
        '<testsuites><testcase classname="c" name="ok"/><testcase classname="c" name="t">'
        '<skipped message="a | b&#10;c"/></testcase></testsuites>',
        encoding="utf-8",
    )
    destination = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(destination))
    assert main([str(path)]) == 1
    assert "| `c::t` | unexpected | a \\| b c |" in destination.read_text(encoding="utf-8")


def test_no_summary_without_the_environment_variable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "report.xml"
    path.write_text(REPORT, encoding="utf-8")
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    monkeypatch.chdir(tmp_path)
    assert main([str(path), "--allow-reason", "rootful", "--allow-reason", "profile"]) == 0
    assert sorted(item.name for item in tmp_path.iterdir()) == ["report.xml"]
