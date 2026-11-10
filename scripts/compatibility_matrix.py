"""Generate or check the CI version/privilege compatibility matrix.

    python scripts/compatibility_matrix.py [--write]

Runner images, targets, Python versions and run counts are read from
``.github/workflows/ci.yml``; the privilege each job runs with and the evidence it
produces come from ``PROFILES`` below, which must name exactly the workflow's
jobs. The rendered table is kept between markers in
``docs/reference/tested-platforms.md``. Without ``--write`` the script fails when
the page is out of date, so the published matrix cannot drift from CI.
"""

from __future__ import annotations

import argparse
import itertools
import re
import sys
from dataclasses import dataclass
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = Path(".github/workflows/ci.yml")
PAGE = Path("docs/reference/tested-platforms.md")
START = "<!-- compatibility-matrix:start -->"
END = "<!-- compatibility-matrix:end -->"


@dataclass(frozen=True, slots=True)
class Profile:
    """Reviewed facts about one CI job that the workflow file cannot express."""

    privilege: str
    evidence: str


PROFILES = {
    "lint": Profile(
        "Runner user",
        "Ruff, the Ruff formatter, Pyrefly for Linux, Windows and macOS, repository "
        "validation and this matrix",
    ),
    "test": Profile(
        "Runner user; hosted Windows accounts are administrators",
        "Unit, property-based, contract and skill tests; Windows Job Object and "
        "AppContainer tests on Windows images",
    ),
    "lowest": Profile("Runner user", "The full suite with the lowest direct dependencies"),
    "package": Profile(
        "Runner user",
        "sdist and wheel build, `twine check --strict`, the core wheel without extras and "
        "with the S3 extra",
    ),
    "docs": Profile("Runner user", "Strict Zensical build, link check and diagram check"),
    "markdown": Profile("Runner user", "`markdownlint-cli2`"),
    "distro": Profile(
        "Unprivileged user in the distribution container",
        "The core suite on each distribution's libc and file system",
    ),
    "bsd": Profile("root in a BSD virtual machine", "The core suite against the built wheel"),
    "live-podman": Profile(
        "Rootless engine as the runner user; rootful engine (runc, CRIU) and a root "
        "client for checkpoints",
        "Podman backend, resource limits, pod budgets, checkpoints, snapshots, the remote "
        "service, S3 and every Podman example",
    ),
    "live-podman-ssh": Profile(
        "Rootless engine reached over `ssh://` with a dedicated key",
        "The rootless Podman suite and examples through a remote connection",
    ),
    "live-docker": Profile(
        "Rootful Docker Engine through the runner's socket",
        "Docker backend, workspaces and snapshots",
    ),
    "live-kubernetes": Profile(
        "Cluster admin for setup; tests use a least-privilege operator ServiceAccount",
        "Kubernetes Pods and Jobs, RBAC, NetworkPolicy, multi-node scheduling and orphan "
        "recovery on kind",
    ),
    "live-linux": Profile(
        "Unprivileged user in a delegated systemd scope",
        "Linux namespaces, cgroup v2 limits, seccomp and Landlock",
    ),
    "live-macos": Profile("Runner user", "macOS Seatbelt backend and its example"),
    "live-windows": Profile(
        "Administrator runner account; workloads in Job Objects and AppContainers",
        "Windows Job Object, restricted token and AppContainer backends and examples",
    ),
    "coverage": Profile("Runner user", "Combined branch coverage gate across every job"),
}


@dataclass(frozen=True, slots=True)
class Row:
    """One CI job as published in the matrix."""

    job: str
    name: str
    runners: tuple[str, ...]
    targets: tuple[str, ...]
    pythons: tuple[str, ...]
    runs: int
    profile: Profile


def _strings(value: object) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, list):
        return tuple(str(item) for item in value)
    return (str(value),)


def _expression(text: str, key: str) -> bool:
    return re.search(r"\$\{\{\s*matrix\." + re.escape(key) + r"\s*\}\}", text) is not None


def _step_python(steps: object) -> tuple[str, ...]:
    if not isinstance(steps, list):
        return ()
    for step in steps:
        options = step.get("with") if isinstance(step, dict) else None
        version = options.get("python-version") if isinstance(options, dict) else None
        if isinstance(version, str) and "${{" not in version:
            return (version,)
    return ()


def rows(workflow: dict[str, object]) -> list[Row]:
    """Describe every job of ``workflow`` in file order."""
    jobs = workflow.get("jobs")
    if not isinstance(jobs, dict):
        raise ValueError("the workflow has no jobs mapping")
    missing = sorted(set(jobs) - set(PROFILES))
    stale = sorted(set(PROFILES) - set(jobs))
    if missing or stale:
        raise ValueError(f"PROFILES must name every CI job: missing {missing}, stale {stale}")
    result: list[Row] = []
    for job, definition in jobs.items():
        if not isinstance(definition, dict):
            raise ValueError(f"{job}: job definition is not a mapping")
        strategy = definition.get("strategy")
        matrix = strategy.get("matrix", {}) if isinstance(strategy, dict) else {}
        if not isinstance(matrix, dict):
            raise ValueError(f"{job}: matrix is not a mapping")
        include = [entry for entry in matrix.get("include", ()) if isinstance(entry, dict)]
        axes = {key: _strings(value) for key, value in matrix.items() if key != "include"}
        runs = len(include) or (len(list(itertools.product(*axes.values()))) if axes else 1)
        runs_on = str(definition.get("runs-on", ""))
        runners = axes.get("os", ()) if _expression(runs_on, "os") else (runs_on,)
        targets = axes.get("image", ()) or tuple(
            str(entry["os"]) for entry in include if "os" in entry
        )
        pythons = (
            axes.get("python-version")
            or tuple(dict.fromkeys(str(entry["python"]) for entry in include if "python" in entry))
            or _step_python(definition.get("steps"))
        )
        name = re.sub(r"\s+(on|with)\s+(Python\s+)?\$\{\{.*$", "", str(definition.get("name", job)))
        result.append(Row(job, name.strip(), runners, targets, pythons, runs, PROFILES[job]))
    return result


def render(table: list[Row]) -> str:
    """Render ``table`` as the Markdown block stored between the page markers."""
    lines = [
        START,
        "",
        "Generated from the CI workflow by `scripts/compatibility_matrix.py`; "
        "`scripts/validate_repository.py` fails when it is out of date. "
        f"One push runs {sum(row.runs for row in table)} jobs.",
        "",
        "| Job | Runs | Runners | Targets | Python | Privilege | Evidence |",
        "| --- | --- | --- | --- | --- | --- | --- |",
    ]
    for row in table:
        cells = (
            f"{row.name} (`{row.job}`)",
            str(row.runs),
            ", ".join(row.runners) or "-",
            ", ".join(row.targets) or "-",
            ", ".join(row.pythons) or "-",
            row.profile.privilege,
            row.profile.evidence,
        )
        lines.append("| " + " | ".join(cell.replace("|", "\\|") for cell in cells) + " |")
    lines.extend(["", END])
    return "\n".join(lines)


def expected_page(root: Path) -> tuple[str, str]:
    """Return the current page and the page with a freshly rendered matrix."""
    workflow = yaml.safe_load((root / WORKFLOW).read_text(encoding="utf-8"))
    if not isinstance(workflow, dict):
        raise ValueError(f"{WORKFLOW} is not a mapping")
    page = (root / PAGE).read_text(encoding="utf-8")
    if page.count(START) != 1 or page.count(END) != 1 or page.index(START) > page.index(END):
        raise ValueError(f"{PAGE} must contain one {START} ... {END} block")
    before, rest = page.split(START, 1)
    _, after = rest.split(END, 1)
    return page, before + render(rows(workflow)) + after


def stale_matrix(root: Path) -> str | None:
    """Return an error message when the published matrix differs from CI, else ``None``."""
    try:
        current, expected = expected_page(root)
    except (OSError, ValueError, yaml.YAMLError) as error:
        return str(error)
    if current != expected:
        return f"{PAGE} is out of date; run python scripts/compatibility_matrix.py --write"
    return None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--write", action="store_true", help="update the page in place")
    arguments = parser.parse_args(argv)
    if arguments.write:
        try:
            _, expected = expected_page(arguments.root)
        except (OSError, ValueError, yaml.YAMLError) as error:
            print(error, file=sys.stderr)
            return 1
        (arguments.root / PAGE).write_bytes(expected.encode("utf-8"))
        return 0
    error = stale_matrix(arguments.root)
    if error is not None:
        print(error, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
