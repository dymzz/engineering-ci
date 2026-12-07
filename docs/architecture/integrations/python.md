# Python Runtime and Tooling

Inventory: [technology](../technology.md). Up: [Integrations](README.md).

## Python

- **Status:** adopted
- **Pin:** `>=3.14` — `pyproject.toml`, `.dagger/pyproject.toml`; `3.14` — `.python-version`,
  the Dagger repository container and release Workflow
- **Used by:** the entire project codebase in `src/` and `.dagger/src/`
- **Contract:** [repository overview](../repository-overview.md)
- **Verify:** version declarations match across manifests and configuration
- **Verified:** 2026-10-14 @ `963d809a295f`

## uv and uv_build

- **Status:** adopted
- **Pin:** `uv_build>=0.12.23,<0.13.0` — `pyproject.toml`; `uv_build>=0.8.4,<0.9.0` —
  `.dagger/pyproject.toml`; uv `0.12.23` — release Workflow setup; native check image is declared in `repository.py`,
  `.github/workflows/reusable-python-ci.yml`
- **Used by:** dependency resolution, lockfiles (`uv.lock`, `.dagger/uv.lock`), wheel builds
  and virtual environment management
- **Contract:** [local checks](../local-checks.md)
- **Verify:** `uv lock --check`, `uv build --wheel`
- **Verified:** 2026-10-15 @ `04388dbdcf7a`

## pytest

- **Status:** adopted
- **Pin:** `pytest==9.0.3` — `pyproject.toml` (`dev` group); `pytest>=9.1.1` —
  `.dagger/pyproject.toml` (`dev` group)
- **Used by:** running unit, process, and integration test suites
- **Contract:** [testing](../testing/README.md), [pytest reporting](../testing/pytest-reporting.md)
- **Verify:** `dagger check --engineering-ci --check=tests`
- **Verified:** 2026-10-14 @ `963d809a295f`

## Hypothesis

The `dev` group pins Hypothesis in [pyproject.toml](../../../pyproject.toml).
The [wire properties](../../../tests/test_identity_wire.py) exercise nested
JSON, observed byte digests, and the existing reference grammars through
the pytest entry and their real consumer boundaries.

## jsonschema and referencing

- **Status:** adopted
- **Pin:** `jsonschema>=4.23.0`, `referencing>=0.35.0` — `pyproject.toml`, locked in `uv.lock` and `.dagger/uv.lock`
- **Used by:** `src/engineering_ci/identity/wire.py` (`SchemaRegistry`, `decode_document`, `validate_document`), `src/engineering_ci/identity/schemas/*.schema.json`, and `src/engineering_ci/configuration/wire.py` (`restore_declared_config`)
- **Contract:** Draft 2020-12 compiled validators with strict Python `int` checking and fail-closed local URN `$ref` registry (no network/external resolution)
- **Verify:** `tests/test_identity_wire.py`, `tests/test_config_binding.py`

## pytest-cov

- **Status:** adopted
- **Pin:** `pytest-cov==7.0.0` — `pyproject.toml` (`dev` group)
- **Used by:** `.dagger/src/engineering_ci_module/pytest_quality.py` — enforces minimum line coverage
  and outputs XML/JSON reports
- **Contract:** [quality gates](../testing/quality-gates.md)
- **Verify:** `tests/test_pytest_quality.py`
- **Verified:** 2026-10-14 @ `963d809a295f`
