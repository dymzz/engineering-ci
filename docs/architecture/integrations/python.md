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
- **Used by:** `src/engineering_ci/identity/wire.py` (`SchemaRegistry`, `decode_document`, `validate_document`), `src/engineering_ci/identity/schemas/*.schema.json`, and `src/engineering_ci/configuration/wire.py` (`validate_config_values`, `restore_declared_config`)
- **Contract:** Standard Draft 2020-12 compiled validators with explicit field-bound strict version parsing (`parse_version` for root/normalized `schema_version` and reference-domain `config_ref.version`), full-string anchored patterns (`(?![\s\S])`), and fail-closed local non-network (`eci-schema:///` / `urn:`) `$ref` registry
- **Verify:** `tests/test_identity_wire.py`, `tests/test_config_binding.py`

## datamodel-code-generator

- **Status:** adopted
- **Pin:** `datamodel-code-generator==0.108.0` — invoked via `uvx` to generate pure stdlib `typing.TypedDict` modules under `src/engineering_ci/identity/wire_types/` from `src/engineering_ci/identity/schemas/*.schema.json` (not a runtime dependency)
- **Used by:** `src/engineering_ci/identity/wire_types/`, consumed by `hygiene.py`, `sources.py`, and `selection.py`
- **Contract:** Deterministic generation (`--output-model-type typing.TypedDict --no-use-closed-typed-dict --use-double-quotes --formatters builtin --target-python-version 3.11 --use-standard-collections --use-union-operator --disable-timestamp`) with zero runtime third-party imports
- **Verify:** `tests/test_config_binding.py` and static type verification with Pyright

## pytest-cov

- **Status:** adopted
- **Pin:** `pytest-cov==7.0.0` — `pyproject.toml` (`dev` group)
- **Used by:** `.dagger/src/engineering_ci_module/pytest_quality.py` — enforces minimum line coverage
  and outputs XML/JSON reports
- **Contract:** [quality gates](../testing/quality-gates.md)
- **Verify:** `tests/test_pytest_quality.py`
- **Verified:** 2026-10-14 @ `963d809a295f`
