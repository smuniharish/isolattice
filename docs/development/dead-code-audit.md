# Dead-code audit

This report records the 0.4.0 source-level audit for unused and orphaned code. It
covers `src/isolattice` (including optional extras and platform helpers), `tests`,
`scripts`, `examples`, `isolattice-skills`, the contributor skills and instructions,
and `pyproject.toml`.

## Method

| Check | Tool or technique | Result |
| --- | --- | --- |
| Unused imports, redefinitions and locals | `ruff check . --select F401,F811,F841` | No findings |
| Unused functions, classes, attributes and variables | `uvx vulture src scripts isolattice-skills examples --min-confidence 60` | 36 candidates, all false positives (see below) |
| Private module-level symbols and private methods referenced only at their definition | AST scan of `src` against all Python files in the repository | None |
| Private `src` symbols referenced only from tests | AST scan of `src` against `src` alone | None |
| Orphan modules | Each `src/isolattice` module name searched in `src` and `tests` | None; the only single-reference module is imported conditionally on Windows |
| Orphan scripts | Each `scripts` file name searched across the repository | None |
| Test helpers and `conftest.py` fixtures | AST scan of fixtures against all test files | None unused |
| Compatibility code | Search for `warnings.warn` calls and compatibility or legacy paths | None |
| Dependencies | Each runtime extra and dependency group mapped to its imports or tool use | All used |

## Removed

Nothing was removed. No candidate had evidence that it was unreachable. The
single-object API migration in 0.4.0 replaced the scalar signatures in place, so
it left no superseded implementations or wrappers.

## Candidates retained

| Candidate | Why it stays |
| --- | --- |
| `traceback` parameters of `__aexit__` in `runtime`, `observability`, `shutdown`, `supervision` and `remote.server` | Required by the async context-manager protocol |
| ctypes structure fields in `_windows_helper` and `windows` (`cb`, `dwFlags`, `hStdInput`, `lpAttributeList`, `dwSize` and others) | Read by the Windows API through the structure layout |
| `_linux_helper` Landlock attributes (`handled_access_net`, `scoped`) | Read by the kernel through the ruleset structure |
| `tarfile.TarInfo` assignments (`mtime`, `pax_headers`, `uname`, `gname`) in `docker` and `_native` | Normalise archive metadata; the assignment is the effect |
| `NetworkProtocol.UDP` and `SCTP`, `ExecutionResult.duration` and the public properties flagged in `runtime`, `observability` and `shutdown` | Public API; internal references are not required |
| `Sandbox.list_artifacts` and `Sandbox.delete_artifact` | Public API, exercised by the unit tests |
| `handle_starttag` in `scripts/check_site_links.py` and `scripts/validate_repository.py` | `html.parser.HTMLParser` callback |
| `run_fixed_command` in the FastAPI example | Registered by the `@app.get` decorator |
| `NotebookNode` import in the Jupyter example | Used through a string `cast` |
| `from_environment` in the store template | Documented template entry point for downstream stores |
| `remote/_windows_journal_security.py` | Imported by `remote/_journal.py` only on Windows |
| `scripts/podman-machine/install.sh` | Embedded by `Install-IsolatticeRootless.ps1` |

## Dependencies

| Dependency | Use | Decision |
| --- | --- | --- |
| `aiobotocore` (`s3`) | `isolattice.s3` | Retained |
| `opentelemetry-api`, `opentelemetry-sdk` (`otel`) | `isolattice.otel` | Retained |
| `fastapi`, `httpx2` (`fastapi`) | FastAPI example; `httpx2` backs `TestClient` | Retained |
| `cryptography` (`signing`) | `isolattice.signing` | Retained |
| `aiohttp` (`remote`) | `isolattice.remote` transport | Retained |
| `coverage`, `pytest-cov` | CI coverage gate (`--cov`) | Retained |
| `hypothesis`, `pytest` | Test suite | Retained |
| `ipykernel`, `nbclient`, `nbformat` | Jupyter example and its live test | Retained |
| `markdown`, `pyyaml`, `skills-ref` | Repository validator and skill tests | Retained |
| `ruff`, `pyrefly`, type stubs, `zensical`, `mkdocstrings-python` | Lint, type checking and documentation | Retained |

The core package keeps no runtime dependencies.

## Limits

Static analysis cannot prove that public API is unused by downstream code, and
dynamic loading through `load_trusted_plugin` and platform-conditional imports
hide some references. This audit therefore does not claim the repository is free
of dead code. It found no removable code under the checks above. Repeat it when
removing features or extension points.
