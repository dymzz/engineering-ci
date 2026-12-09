# Technology Inventory

Technologies engineering-ci uses directly, their adoption status and where each is integrated.
Source code, dependency manifests and configuration are authoritative; this page records
relationships only. Maintenance rules: [documentation conventions](../conventions.md).

## Status values

| Status | Meaning | Required evidence |
| --- | --- | --- |
| `adopted` | Used by current code, configuration or CI and supported by the project | Usage in source, configuration or CI, and a pin in a manifest or configuration |
| `experimental` | Implemented but opt-in, partially verified or without a compatibility promise | Usage in source, the open gap and the promotion or removal criterion |
| `planned` | Documented direction with no implementation | Link to the decision; never described as available |
| `removed` | No longer used; kept to record the replacement and retained compatibility | Removal confirmed in source and manifests |

## Inventory

| Technology | Status | Scope | Integration |
| --- | --- | --- | --- |
| Python | adopted | runtime | [python](integrations/python.md#python) |
| jsonschema and referencing | adopted | runtime — standard Draft 2020-12 wire validation and controlled local `$ref` resolution | [python](integrations/python.md#jsonschema-and-referencing) |
| datamodel-code-generator | adopted | code generation — deterministic stdlib `TypedDict` generation from bundled JSON Schemas (invoked via `uvx`, never a runtime dependency) | [python](integrations/python.md#datamodel-code-generator) |
| uv and uv_build | adopted | build, development, CI | [python](integrations/python.md#uv-and-uv_build) |
| pytest | adopted | development, CI | [python](integrations/python.md#pytest) |
| Hypothesis | adopted | wire contract properties in the development test suite | [python](integrations/python.md#hypothesis) |
| pytest-cov | adopted | development, CI | [python](integrations/python.md#pytest-cov) |
| Dagger engine and module | adopted | CI, PR check graph, container execution | [dagger](integrations/dagger.md#dagger-engine-and-module) |
| Dagger Python SDK and packaging | adopted | CI module runtime | [dagger](integrations/dagger.md#dagger-python-sdk-and-packaging) |
| Docker | adopted | container runtime | [dagger](integrations/dagger.md#docker) |
| GitHub Actions | adopted | CI, release workflow | [github-actions](integrations/github-actions.md#github-actions) |
| Reusable Python CI Workflow | adopted | CI orchestrator | [github-actions](integrations/github-actions.md#reusable-python-ci-workflow) |
| Ruff | adopted | development, CI | [tools](integrations/tools.md#ruff) |
| Lefthook | adopted | development, local Git hooks | [tools](integrations/tools.md#lefthook) |
| Tach | adopted | repository Verify and applicable `python-ci` graph check, and Selection input | [project adoption](testing/python-static-analysis.md#engineering-ci-project-adoption) |
| Vulture | adopted | repository Verify and applicable `python-ci` at confidence 80 | [project adoption](testing/python-static-analysis.md#engineering-ci-project-adoption) |
| Pyright | adopted | native repository contract Check in Verify and applicable `python-ci` | [project adoption](testing/python-static-analysis.md#engineering-ci-project-adoption) |
| deptry | adopted | repository Verify and applicable `python-ci` for both package roots | [project adoption](testing/python-static-analysis.md#engineering-ci-project-adoption) |
| Lychee | adopted | offline local documentation links in Verify and applicable `python-ci` | [project adoption](testing/python-static-analysis.md#engineering-ci-project-adoption) |
| Pylint | adopted | advisory R0801 audit across repository tests | [project adoption](testing/python-static-analysis.md#engineering-ci-project-adoption) |
| Git CLI | adopted | development, CI, release | [tools](integrations/tools.md#git-cli) |
| GitHub CLI (gh) | adopted | download, release, API | [tools](integrations/tools.md#github-cli-gh) |
| OSV-Scanner | adopted | dependency security gate | [tools](integrations/tools.md#osv-scanner) |
| OpenTelemetry CI/CD SemConv + `githubreceiver` | experimental | Upstream Collector Contrib `githubreceiver` (Webhook → OTTL SemConv `v1.45.0` → Weaver `v1.45.0` → `#52`/`#66-C`/`#63`/`#61`, [github-receiver config](../configuration/github-receiver.md)) + retired-trace GitHub Attempt/Job witness, LogRecord & phase Histogram (`engineering_ci.cicd_telemetry`); live production receiver deployment remains opt-in | [cicd-telemetry](cicd-telemetry.md) |

## Verification notes

Ruff and Lefthook 2.2.2 are locked in root dev dependencies; Ruff settings are
configured in standard `pyproject.toml`, and Git hook orchestration lives in
`lefthook.yml`. Vulture, Pyright, deptry and Pylint are pinned in the Dagger module and run through
`uvx` in their own environment, so they are not root dev dependencies and never
enter a consumer's lockfile. Lychee 0.24.2 is pinned beside Tach in the Dagger
module and runs offline for `local-links`. Tach 0.35.3 `tach check` enforces
module dependencies; `exact = true` rejects an unused declared dependency.
`tach check --interfaces` exists, and this repository declares no interfaces.
That check command has no visibility flag. The file map's source root is
`src`, so `.dagger` and `tests` stay outside the architecture graph (Tach's
cross-package limit, upstream issue 942). `src` does not import
`engineering_ci_module` or `vesryn`. An undeclared import of either is deptry
`DEP001` on the library scan and on the Dagger module scan. That is the
cross-package and direct-import isolation in this repository. Import Linter
and Grimp are not adopted and are not installed. A repository-wide import
regex is not that rule.
The removed host Runner, input receipt cache and YAML
mirror validator are not integration layers.
