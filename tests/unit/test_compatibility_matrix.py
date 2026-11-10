from pathlib import Path

import pytest
import yaml

from scripts.compatibility_matrix import (
    END,
    PAGE,
    PROFILES,
    START,
    WORKFLOW,
    main,
    render,
    rows,
    stale_matrix,
)

ROOT = Path(__file__).resolve().parents[2]


def _workflow() -> dict[str, object]:
    workflow = yaml.safe_load((ROOT / WORKFLOW).read_text(encoding="utf-8"))
    assert isinstance(workflow, dict)
    return workflow


def _jobs(workflow: dict[str, object]) -> dict[str, object]:
    jobs = workflow["jobs"]
    assert isinstance(jobs, dict)
    return jobs


def _fixture(tmp_path: Path, page: str) -> Path:
    (tmp_path / WORKFLOW).parent.mkdir(parents=True)
    workflow = (ROOT / WORKFLOW).read_text(encoding="utf-8")
    (tmp_path / WORKFLOW).write_text(workflow, encoding="utf-8")
    (tmp_path / PAGE).parent.mkdir(parents=True)
    (tmp_path / PAGE).write_text(page, encoding="utf-8")
    return tmp_path


def test_published_matrix_matches_the_workflow() -> None:
    assert stale_matrix(ROOT) is None


def test_every_ci_job_has_a_reviewed_profile() -> None:
    assert set(PROFILES) == set(_jobs(_workflow()))


def test_rows_expand_matrices_and_include_lists() -> None:
    table = {row.job: row for row in rows(_workflow())}
    assert table["test"].runs == len(table["test"].runners) * len(table["test"].pythons)
    assert "windows-11-arm" in table["test"].runners
    assert table["test"].name == "Test"
    assert table["bsd"].targets == ("FreeBSD", "OpenBSD", "NetBSD")
    assert table["bsd"].runs == 3
    assert table["distro"].runs == len(table["distro"].targets) * 2
    assert table["live-macos"].runners == (
        "macos-15",
        "macos-26",
        "macos-15-intel",
        "macos-26-intel",
    )
    assert table["lint"].pythons == ("3.14",)
    assert table["markdown"].pythons == ()


def test_unmapped_or_stale_jobs_are_rejected() -> None:
    workflow = _workflow()
    jobs = _jobs(workflow)
    jobs["unreviewed"] = {"runs-on": "ubuntu-latest", "steps": []}
    with pytest.raises(ValueError, match=r"missing \['unreviewed'\]"):
        rows(workflow)
    del jobs["unreviewed"], jobs["lint"]
    with pytest.raises(ValueError, match=r"stale \['lint'\]"):
        rows(workflow)


def test_render_counts_every_run() -> None:
    table = rows(_workflow())
    block = render(table)
    assert block.startswith(START)
    assert block.endswith(END)
    assert f"One push runs {sum(row.runs for row in table)} jobs." in block
    assert "(`live-kubernetes`)" in block


def test_stale_page_fails_and_write_repairs_it(tmp_path: Path) -> None:
    root = _fixture(tmp_path, f"# Page\n\n{START}\nold\n{END}\n\nTail\n")
    assert stale_matrix(root) is not None
    assert main(["--root", str(root)]) == 1
    assert main(["--root", str(root), "--write"]) == 0
    assert stale_matrix(root) is None
    assert main(["--root", str(root)]) == 0
    page = (root / PAGE).read_text(encoding="utf-8")
    assert page.startswith(f"# Page\n\n{START}")
    assert page.endswith(f"{END}\n\nTail\n")


@pytest.mark.parametrize("page", ["no markers", f"{END}\n{START}", f"{START}{START}{END}"])
def test_missing_or_misordered_markers_are_reported(tmp_path: Path, page: str) -> None:
    root = _fixture(tmp_path, page)
    assert "must contain one" in str(stale_matrix(root))
    assert main(["--root", str(root), "--write"]) == 1
