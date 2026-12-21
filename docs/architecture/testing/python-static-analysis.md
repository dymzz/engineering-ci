# Python static-analysis scanners

Vulture, Pyright, deptry and Pylint are available as independent Dagger
functions. Every scanner runs from its own pinned environment and keeps the
consumer's project unchanged.

The public scanner functions retain their original reports. Engineering CI
uses those reports for its own scoped type check and test duplication audit.

## Functions and defaults

| Function | Required | Optional, with default | Return |
| --- | --- | --- | --- |
| `python_vulture` | source, python-version | scan-path=`.`, min-confidence=`0`, exclude=``, whitelist-path=``, extra-paths=``, git-token | JSON report |
| `python_pyright` | source, python-version | scan-path=`.`, config=``, level=``, target-python-version=``, use-project-environment=`true`, git-token | JSON report |
| `python_deptry` | source, python-version | scan-path=`src`, config=``, extend-exclude=``, per-rule-ignores=``, git-token | JSON report |
| `python_pylint` | source, python-version | scan-paths=`["src"]`, min-similarity-lines=`4`, rcfile=``, ignore-paths=``, git-token | JSON report |

The public functions return reports and do not gate CI by themselves. This
repository's Verify and applicable `python-ci` Checks `vulture`, `deptry`,
`tach` and `local-links` raise unless that same run is clean. A caller still
declares its own Check and raises on `outcome`:

```python
@function
@check
async def vulture(src: dagger.Directory) -> None:
    report = json.loads(await engineering_ci.python_vulture(src, "3.14", "src"))
    if report["outcome"] != "clean":
        raise RuntimeError(report["reason"])
```

`outcome` is `clean`, `findings`, `not_executed` or `failure`. Treat anything
other than `clean` as a non-pass; there is no implicit clean state.

## Pinned versions and the check environment

`.dagger/src/engineering_ci_module/python_static.py` pins one version per scanner and
is the only place that states them. The scanners run through
`uvx --from <tool>==<version>`, so their environment is built separately from
the consumer's.

The consumer's `pyproject.toml`, `uv.lock` and source files are never written.

For repository test duplication audits, the existing Pylint R0801 function scans
`tests` with `min-similarity-lines=4` and no ignore paths. That is this
repository's audit scope. `python_pylint` stays a generic command: an omitted
scan path still means `src`, which is the public default and not this audit.
`duplicate_a` and `duplicate_b` stay the intentional R0801 positive. An empty
scan and a file Pylint itself skips stay native exit 0 and `[]`. The stored
report identifies candidates. Same witness data is shared. Different
authorization, phase, or failure assertions stay separate.

```sh
dagger api call python-pylint --python-version=3.14 --scan-paths=tests
```

The root Ruff gate also consumes the locked high-signal pytest rules from
`pyproject.toml`, including duplicate parameters and ineffective fixture marks.
`uv sync --locked` prepares the project interpreter for import resolution.
Pyright uses its upstream `nodejs` extra and a pinned `nodejs-wheel` in the
isolated scanner environment. The scanner and its version fixture share that
preparation, and the uv cache retains the downloaded runtime and scanner packages.

<a name="engineering-ci-project-adoption"></a>

## Engineering CI project adoption

Lefthook Verify runs the repository type check. The `python-ci` job runs it
for applicable repository Source changes and full verification. Use the
single Check and report commands for review of the public Source, Expected,
Native Result and configuration boundaries.

```sh
dagger check --engineering-ci --check=pyright-contracts --progress=logs
dagger check --engineering-ci --check=vulture --progress=logs
dagger check --engineering-ci --check=deptry --progress=logs
dagger check --engineering-ci --check=tach --progress=logs
dagger check --engineering-ci --check=local-links --progress=logs
dagger api call python-pyright --source=. --python-version=3.14 --config=pyproject.toml --scan-path=
```

`vulture` scans `src`, `.dagger/src` and `tests` once, excludes `tests/fixtures`,
and passes `config/vulture_whitelist.py`. The enforced confidence is 80.
A confidence-60 survey of those same roots is stored at
`docs/verification/vulture-2.16/confidence-60.txt`. It names the Dagger
`@function` methods, pytest hooks, and HTTP handler methods. Those are
framework entry points, so they stay, and confidence 60 is not the gate.
Private functions and test callbacks with no caller were removed. Wire schema
names, compatibility wrappers, and public functions stay: no in-repository
reader is not enough to retire a published name. The whitelist keeps the
single parameter `weaver_rule`,
which current callers and the #184 plan still pass while Expected consumption
stays with #184.

`deptry` runs once for `src` with the root `[tool.deptry]` config and once for
`.dagger/src` with the module config. `package_module_name_map` records import
names that differ from distribution names (`grpcio`/`grpc`, `protobuf`/`google`,
`opentelemetry-proto`/`opentelemetry`, `dagger-io`/`dagger`). `pytest` and
`_pytest` stay dev-group or optional bindings and are ignored only for those
rules. `weaver_runtime.py` is excluded from the module scan: its container pins
in `weaver-requirements.txt` conflict with `engineering-ci`'s
`opentelemetry-proto` range, and deptry ignores a requirements file when the
working directory's `[project]` table is present. The same Check builds a
directory that contains only the entrypoint, its sibling module and that
requirements file, then runs deptry there. A same-named path in the candidate
is not part of that directory. A comment that names a package is not a declaration.

`tach` runs the existing pinned `tach check` once. The [Tach 0.35.3
dependency map](../../verification/tach-0.35.3/dependency-map.json) records 62
production files under `src`. Its entries point from a file to its imports.
For `selection.py`, nine files directly import it, and native
`tach map --direction dependents --closure src/engineering_ci/selection.py`
reports 23 members including the input file. The standalone graph leaves
`tests/_git_repo.py` and `tests/test_reconciliation.py` outside that scope.
The existing Selection policy escalates those shared paths. It also escalates
shared test modules such as `test_release_manifest.py`, `test_security_policy.py`
and `test_hooks.py` whose consumer closure the standalone graph cannot prove.
The audited `test_dependency_security.py` mapping and ordinary direct test
selection still target their covered consumers. The source-bound
native graph and replay are owned by [#184](https://github.com/dymzz/engineering-ci/issues/184)
and used in the joint candidate. Standalone Selection retains its declared
targets. With `verify_test_dependencies` enabled, it verifies a changed test
file's native dependent closure against those targets using the candidate
Source. Worktree files are observed before and after the scan. Commit and
Index modes use the verified Git tree. Direct selection, dependent coverage,
and both Source inventories recognize pytest's default prefix and suffix test
filenames with pytest's platform-specific case matching. If a changed or
reached test module can be imported through a nested pytest import root
outside the roots modeled by Tach, or the native
evidence is otherwise unavailable, Selection defers collection to pytest
within the bound test directory. Observed dependents outside the selection
trigger the Source inventory fallback. Covered direct selections remain precise.

Shared pytest setup can serve consumers with no import edge to the provider.
If Tach reaches a `conftest.py` or another configured global input, Selection
uses native directory collection. For opt-in pytest dependency checks,
Selection reuses the bound pytest launcher to observe plugin and shared
fixture origins after Pluggy reports the outcome of the entire
`pytest_collection` call. That boundary includes the collection hooks and
their wrapper teardown. A successful probe publishes origins and exits before
pytest dispatches `pytest_runtestloop`. If `session.testsfailed`,
`session.shouldfail`, or `session.shouldstop` is set, the observer exits with
`pytest.ExitCode.INTERRUPTED` (`2`) and leaves plugin observations unset.
Exceptions raised during collection, including `pytest.exit(0)`, retain
pytest's own exit handling with observations unset. For read-only
previews on commit or index Sources, the probe reuses the already-materialized
candidate checkout and environment instead of re-checking the host checkout
tree (actual execution entry points keep `worktree_tree_refusal` and
`index_source_refusal`). It uses pytest's effective configuration, environment
and registration API, distinguishes module-local fixtures via `fixturedef.baseid`
against `config.rootpath` so ordinary test files with local fixtures do not
falsely escalate, matches origins against the captured candidate Python files,
and falls back to directory collection on any affected, unbound, or failed
observation. The literal `pytest_plugins` check continues to cover static
declarations.

The follow-up to [Review 6441940279](https://github.com/dymzz/engineering-ci/pull/195#pullrequestreview-6441940279)
stops the preview probe at the collection boundary so a competing runtest
hook cannot execute the selected test bodies. The regression cases cover
registration and early exit in a collection wrapper, as well as precise
cross-checkout preview with a competing runtest hook.

The Windows follow-up to [Review 6439805262](https://github.com/dymzz/engineering-ci/pull/195#pullrequestreview-6439805262)
closed the remaining `F11-R7-R1` and `F09` findings on top of `a257f56`.
In pytest `9.0.3`, `CollectError` in `pytest_collect_file` escalated to
`./tests` across `worktree`, `index` and `commit` (native exit `2`,
`Interrupted: 1 error during collection`); `pytest.exit(0)` in
`pytest_collection_modifyitems` preserved exit `0` with
`startup_plugin_sources=None` and escalated to `./tests` (while
`pytest.exit(0)` in `pytest_collect_file` became a collection error caught via
`session.testsfailed` with exit `2`). On this repository (`a257f56`), live
observation took `2.291s`, returned the 6 shared plugin/fixture origins, and
kept `tests/test_identity_time.py` and `tests/test_execution.py` targeted.
Native Lychee `0.24.2` and `ci-applicability` confirmed that root `.ignore`,
`docs/.ignore` and `docs/sub/.ignore` trigger `local-links=applicable`
(`lychee_rc=0` vs `--no-ignore` `rc=2`), whereas `tests/.ignore` and
`.dagger/.ignore` remain `not_applicable` (`.dagger/.ignore` left explicit
`.dagger/AGENTS.md` failing with `rc=2` both with and without `--no-ignore`).
Sealed Windows pytest `20261221T211240-28531684` (`report_sealed=true`, JUnit
SHA-256 `b0c7da44ae42e226f6a6e53fc6b8e65392981ed8f58c36f1fad535a474866880`)
passed 70/70 targeted JUnit cases (`0` `SubTestReport` events); `tach check
--exact` and Pyright `1.1.414` reported 0 errors and 0 warnings.

The Windows follow-up to [Review 6436199445](https://github.com/dymzz/engineering-ci/pull/195#pullrequestreview-6436199445)
reproduced the `pytest_collect_file` false pass on `0a1b8a6` across `worktree`,
`index` and `commit` (only `tests.test_review_provider` ran). On the repaired
candidate, nine registration scenarios (`collect_file`, `makemodule`, `config`,
`hook`, `env`, `object`, `import`, `plugins`, `ancestor`) ran across `worktree`,
opt-in `index` and `commit` (27/27 executed the failing consumer and returned
exit 1; 9/9 passing controls passed; independent `tests/test_pkg.py` remained
targeted across `worktree`, `commit` and cross-checkout `commit --head <target>`
preview). On this repository (101 test files, 2,601 items), observation took
`2.344s`, returned the 6 shared plugin/fixture origins, and kept both
`tests/test_identity_time.py` and `tests/test_execution.py` (which defines a
module-local fixture) targeted. Empirical probes with pinned Lychee `0.24.2`
confirmed that root `lychee.toml` (`rc 0 -> 2`) and `.lycheeignore` (`rc 2 -> 0`)
are auto-loaded while `.lychee.toml` and `docs/lychee.toml` are not; both are
tracked in `LOCAL_LINK_CONFIG_FILES` for `local-links` applicability only (not
`LOCAL_LINK_ROOT_FILES` scan targets). Sealed Windows pytest
`20261221T162956-9723a6f2` (`report_sealed=true`, JUnit SHA-256
`9cd4dfec60762f079388e57957ca8de2430d0fe38b65029708525431ff8d3223`) passed
64/64 targeted tests.

The Windows follow-up to [Review 6430667212](https://github.com/dymzz/engineering-ci/pull/195#pullrequestreview-6430667212)
reproduced both false passes on `ede1503`. On the repaired candidate, seven
fixture registration scenarios ran through worktree, opt-in index and commit.
All 21 invocations executed the failing consumer and returned exit 1. The
shared-fixture controls passed, independent test changes remained targeted,
and 48 focused tests passed. The archive includes startup and collection
timings, the native registrations, command logs, JUnit and replay inputs.
[Windows registration evidence](../../verification/pr-195/review-6430667212-pytest-registration.zip)

The Windows follow-up to [Review 6430268073](https://github.com/dymzz/engineering-ci/pull/195#pullrequestreview-6430268073)
reproduced both false passes on `50a3145`. The candidate exercised the
explicit import, literal plugin registration and ancestor conftest cases
through worktree, opt-in index and commit. All nine invocations ran the
consumer and returned exit 1, the fixture controls passed, and ordinary
changes still selected one test module. The focused regression passed 37
nodes. [Windows fixture evidence](../../verification/pr-195/review-6430268073-native-fixtures.zip)

The Windows follow-up to [Review 6429138390](https://github.com/dymzz/engineering-ci/pull/195#pullrequestreview-6429138390)
observed the locked Tach graph and ran both counterexamples and a mixed-case
suffix through worktree, index and commit selection. Pytest executed the
consumer and returned exit 1 in all nine cases. The three pre-change fixtures
passed, and the focused run passed 28 nodes. The broader Selection file
reproduced the same 11 launcher failures on `b4b6c4e` and on the
reviewed baseline `ac120f7`. The archive carries the candidate patch, replay
fixtures, exact commands, exits and native reports.
[Windows Selection evidence](../../verification/pr-195/review-6429138390-native-selection.zip)

The standalone Windows evidence covers 21 targeted tests, the locked static
tools and the native offline link Check. Its manifest binds the tested code
diff to `b6bccb9`. The local joint observations bind to tree `d40972c` and
cover Source-bound two-Ref and Index selection and the negative Dagger link
Check. [Native evidence](../../verification/pr-195/windows-static-selection-20261219.zip) · [Review 6391123731](https://github.com/dymzz/engineering-ci/pull/195#pullrequestreview-6391123731)

The next #195 revision checks the affected-test policy in worktree, Index
and commit modes. All nine shared-provider cases escalate, and the ordinary
test control runs five tests through Selection. The Tach Check also rejects
the separately declared path through a helper into publishing. The archive
contains the source patch and native outputs for both findings.
[Native evidence](../../verification/pr-195/review-6422332746.zip) · [Review 6422332746](https://github.com/dymzz/engineering-ci/pull/195#pullrequestreview-6422332746)

Root `ci-hygiene.toml` selects whitespace and forwarding for commit hooks.
The selection-app fixture also selects docs, vulture, and tach so the host
functions can be tested. Verify and `python-ci` run the pinned Dagger
checks. Commit does not require a host Lychee; the host deletion test skips
when `lychee` 0.24.2 is absent, and the tests job recorded that skip.
`docs/verification/lychee-0.24.2/deleted-nondocument.txt` is host Lychee
0.24.2 on an unchanged document whose `.png` target is missing: exit 2,
`File not found`. The absolute temporary directory was removed from that file.
`local-links` runs the
existing offline Lychee once. Directory names from `entries` keep a trailing
slash; that slash is removed before they are matched. `exists` still
distinguishes a file from a directory. A document root that is absent is not
selected, and the check fails only when that selection is empty. The same
print includes `directory_entries` plus `targets`. Run 48278167331's argv
contained only `README.md` and `AGENTS.md` because `docs/` did not match
`docs`.
The printed payload keeps that run's `observation` (`input_mode`,
`freshness_policy`, digest, argv and execution times). The container uses
`LINK_SOURCE_EXCLUDES`, so documentation that Python checks cannot read is
still visible to Lychee. Remote URLs are not fetched; an offline pass is not
an online-link acceptance. Captured `docs/verification/**/*.txt` transcripts
are excluded; their `file://` lines are command output. A resolved deletion
selects this check even when the deleted path is not itself a document.

Import Linter and Grimp are not installed. The in-package graph is Tach's.
`engineering_ci.release.publishing` reads the recorded pytest exit and JUnit
counts from `engineering_ci.pytest_contracts`. The repository Tach Check
uses the pinned native dependents closure of `release/publishing.py` to
reject a direct or indirect dependency in the reverse direction. That
closure reads the candidate's runtime `.py` files under `src` with a fixed
scan scope. A same-named stub cannot hide the runtime file in that scope.
The declared check uses the candidate's Tach configuration, including domain
and ignore files. The public `tach_check` function keeps that declared-graph
behavior and its stub support.
deptry reports undeclared package imports.

The follow-up for Review 6422646998 replays the workflow decision for a
domain-only change. The guard emits `force_full=false`, the classifier emits
`tach=true`, and the native Check exits with `1` on the invalid edge. A
separate fixture verifies that an excluded relay still fails the protected
closure while the declared check passes. [Native evidence](../../verification/pr-195/review-6422646998-tach-inputs.zip) · [Review 6422646998](https://github.com/dymzz/engineering-ci/pull/195#pullrequestreview-6422646998)

The next #195 follow-up checks an added test consumer against worktree,
Index and commit selection, including native pytest failures and a stale
exact mapping. The native Check controls also cover add, modify and delete
of a nested `.gitignore` and the runtime closure with and without a
same-named stub. [Native evidence](../../verification/pr-195/review-6423978315-native-inputs.zip) · [Review 6423978315](https://github.com/dymzz/engineering-ci/pull/195#pullrequestreview-6423978315)

P1's direct automatic constraints stay on the tools that already express them.
`strict_markers` rejects an unregistered marker decorator. Ruff's default
pyflakes rules reject a same-scope redefinition. Vulture at confidence 80,
deptry, Tach with `exact = true`, and `local-links` are the Verify and
`python-ci` gates. The stored Pylint R0801 report remains the duplicate-code
inventory. No added checker parses `-m`, and no similarity, length, sleep, or
indirect I/O threshold was added.

`--progress=logs` (or `plain`) keeps the Check `print()` same-run evidence visible;
the non-interactive report frontend hides it. The independent `python-pyright`
API call is a separate report, not the repository Check's same-run evidence.

Root `pyproject.toml` specifies Python 3.14 and Pyright's standard rules for these
files under `src/engineering_ci/`:

- `check_contract.py` and `native_producer.py` cover the validated `SourceRef`
  shared by Expected and Native Results and the producer's use of the public
  constructors for Git identity and native exit data.
- `identity/wire.py`, the generated `identity/wire_types/` package,
  `configuration/binding.py` and `configuration/wire.py` cover Schema validation
  and typed configuration binding and restoration.
- `hygiene.py`, `sources.py` and `selection.py` check the paths that consume
  those types when loading TOML or restoring declared configuration.

Pyright resolves imports
through `/workspace/.venv/bin/python`, prepared from the current project's
`uv.lock`. The repository Check requires `clean` from the existing report.
The empty `scan_path` leaves the configured roots in effect. An explicit
positional path, including `.`, selects an alternate native scan scope.

For cross-file test structure review, run one R0801 scan over `tests` with the
existing `python-pylint` command. Findings guide fixture and helper review.
Read the participating files and ranges in each native message because R0801
groups multiple files in one record. The report preserves its native exit and
the audit remains advisory.

The fixed candidate, positive and negative cases, and raw reports are available
in the [project adoption evidence](../../verification/python-static-adoption/README.md).

## Native exit-code semantics

A non-zero status is a finding only where the tool's own semantics say so.

All four tools were executed against their pinned versions and every code below
was observed directly rather than taken from documentation. Each table also
fails closed, so a code path that did not behave as documented becomes a
`failure` and never a pass. `fixture_static_analysis` covers the original
scanner cases. The repository review archive covers the Pyright completeness cases.

| Tool | Exit | Meaning | `outcome` |
| --- | --- | --- | --- |
| vulture | `0` | no dead code | `clean` |
| vulture | `3` | dead code reported | `findings` |
| vulture | `1` | unparsable file or missing path | `failure` |
| pyright | `0` with a valid report, analyzed files, and complete observed inputs | no type errors or scope-limiting diagnostics | `clean` |
| pyright | `0` with analyzed files and an unresolved import or an ignored/missing configuration member reported on stderr | partial analysis, with the native cause retained | `failure` |
| pyright | `0` with `filesAnalyzed: 0` | nothing applicable was analysed | `not_executed` |
| pyright | `0` or `1` without a valid structured JSON report (missing/invalid `summary`, `generalDiagnostics`, or consistent error, warning and information counts) | structured output unavailable | `failure` |
| pyright | `1` with valid structured JSON report and diagnostics | type errors reported | `findings` |
| pyright | `2` | fatal error | `failure` |
| pyright | `3` | configuration could not be parsed | `failure` |
| pyright | `4` | path does not exist | `failure` |
| deptry | `0` with a valid empty JSON array `[]` | no dependency issues | `clean` |
| deptry | `0` without that empty array, or with a non-empty report | structured output does not match the exit | `failure` |
| deptry | `1` with a valid non-empty structured report | dependency issues reported | `findings` |
| deptry | `1` with a missing, empty or invalid report | uncaught exception or unusable report | `failure` |
| deptry | `2` | invalid input or usage | `failure` |
| pylint | `0` with valid empty JSON array `[]` | no duplicate code | `clean` |
| pylint | `0` without valid empty JSON array `[]` (empty/invalid/truncated JSON or unexpected payload) | structured output unavailable | `failure` |
| pylint | `4`/`8`/`16` bits with valid structured JSON diagnostics | warning, refactor or convention messages | `findings` |
| pylint | `4`/`8`/`16` bits without valid structured JSON diagnostics | structured output unavailable | `failure` |
| pylint | `1`/`2`/`32` bits | fatal, error or usage failure | `failure` |

Three consequences are load-bearing:

- deptry and pylint also exit non-zero from an uncaught failure. Only their own
  structured report proves the run reached the point where issues are
  collected, so a missing report is a `failure` and never `findings`.
- Pylint reports a duplicate group as exactly one R0801 message naming both
  members inside its text, not one finding per file. Counting findings
  understates the scope; read the message for the participating files.
- Under `--disable=all --enable=duplicate-code`, pinned Pylint 4.1.3 still
  reports `E0001` for an unparsable target (exit `2|8`, with the R0801 for the
  parsable files kept) and `F0001` for a missing path (exit `1`), so neither can
  pass as a complete scan. Nested non-package and dash-named directories are
  analysed. A directory with no Python file exits `0` with `[]`, and a
  `# pylint: skip-file` file is skipped by Pylint's own semantics. The JSON
  format carries no analysed-file count, so the public adapter cannot tell an
  empty scope from a clean one. A file inventory taken before the scan is not
  an analysed-file count, and a source string `pylint: skip-file` is not a
  native skip. The public function still returns a JSON array. Empty scope and
  skip-file remain the native limitation recorded with the #192 report.
- Pyright's default exclude contains `**/.*`, so a scope under a dot-directory
  is analysed as zero files and exits `0`. That is reported as `not_executed`,
  not `clean`.

Pyright is invoked without `--warnings`, so its exit `3` keeps meaning
"configuration error" here rather than the tool's separate warnings-as-errors
mode.

## Report fields

`schema_version`, `tool`, `pinned_version`, `observed_version`, `policy`,
`exit_code`, `outcome`, `reason`, `finding_count`, `findings`,
`omitted_findings`, `limitations`, `native_json_available`, `native_json`,
`native_truncated`, `stdout` and `stderr`.

Native stdout, stderr, exit codes and structured output are preserved. Pyright
(`--outputjson`) and Pylint (`--output-format=json`) emit their structured JSON
directly on stdout, and `_run_static` / `static_report` consume that stdout
JSON from the same execution. Where a tool writes structured output to a file
(`deptry --json-output`), only that file is read after the same execution; the
scan is never repeated to produce a report. Streams are bounded to the last
8 000 characters and structured output to 1 MiB; when the bound is hit,
`native_truncated` is `true` so the loss is never silent.

`observed_version` is filled only where the tool reports its own version inside
its normal output.

`findings` keeps at most 100 entries and `findings_summary` shows at most 10.
For Pyright the entries are ordered by severity (error, warning, information,
stable within one severity) before either cut, so a decisive error is never the
entry dropped. `finding_count` counts every finding; `omitted_findings` counts
what the report dropped, and the summary reports the number it did not show.

For Pyright, `level="error"` and `level="warning"` bound the severity of the
reported `findings`. Their counts describe that filtered list. The adapter
collects the full native diagnostics once and uses them for `outcome` and
`limitations`. The unfiltered native JSON and streams remain available within
the usual retention bounds. The pinned CLI continues to validate `information`
and returns its native usage error for that value.

## Unresolved dependencies are a stated limit

`use_project_environment` points Pyright's import resolution at the environment
this check already synced, while the Pyright installation stays isolated.
Missing imports, module source, and type stubs are retained as native diagnostics
and summarised in `limitations`. Pyright may emit these diagnostics as warnings
or information with exit `0`. When it also analyzes files, the adapter reports
`pyright_analysis_incomplete` and the repository Check fails. Each
completeness-driving diagnostic keeps its path, line, rule and message in
`limitations` (up to `MAX_INTEGRITY_LIMITATIONS`, with an omission count), so
`level=error` / `level=warning` filters and the findings/summary cuts cannot
drop the reason the run failed. Ordinary warnings remain diagnostics and
preserve a clean outcome when the scope is complete; the repository Check
still prints them in the same-run evidence.

Pyright can report a configuration member it cannot honour on stderr and still
analyze the rest with exit `0`. Observed with the pinned 1.1.414 CLI: a missing
explicit include, an absolute path in `include`, `exclude` or `strict`, a
non-string `include` entry, a non-array `include`, an unrecognized setting, an
invalid rule value, an unsupported `pythonVersion`, a circular `extends`
reference, and an unreadable/unparsable config file message when the loader
emits it. An ignored `include` member or a broken `extends` chain can leave a
file with a real type error unanalyzed while the report stays `errorCount: 0`.
The adapter keeps each such loader line (shape-matched, never by re-parsing
the configuration) before stream truncation, up to `MAX_CONFIG_LIMITATIONS`,
and reports the incomplete analysis using the same outcome. Config read/parse
failures that set the native exit to `3` are already classified as
`configuration_error`. With type errors present the lines stay in
`limitations` next to the `findings`. uv's own download and progress lines and
legitimate "no configuration file found" discovery messages do not match. The
configured roots come from Pyright's project file. `--verbose` cannot combine
with `--outputjson` on this pinned CLI.

The repository `pyright-contracts` Check prints `same_run_evidence(report)`
from the single `_run_static` execution that decided the gate. Lefthook Verify
and `python-ci` invoke it with `--progress=logs` because Dagger v1.0.0-beta.16's
non-interactive report frontend only shows the pass summary and drops
`print()` output; `logs`/`plain` keep the JSON. That stream is the Verify/CI
same-run record for native exit, outcome, bounded findings, limitations and
`native_summary` (including cache hits). Independent `python-pyright` calls use
a different Source filter and are not that Check's same-run evidence.

Pinned 1.1.414 with `--project pyproject.toml` that has no `[tool.pyright]`
table applies defaults, exits `0` for an unused-import sample, and emits no
loader stderr at the default Error log level (`--verbose` cannot combine with
`--outputjson`). The repository Check therefore requires `[tool.pyright]`
before scanning. Public `python_pyright` still uses native config discovery
when `config` is empty.

Pyright reads the consumer's own configuration by default. Passing `config`
selects an explicit `--project` file; passing `target_python_version` sets the
analysed interpreter version.

## Scope boundaries

- Vulture keeps its native confidence, exclude and whitelist handling.
- deptry keeps its native root, exclude, per-rule-ignore and config handling.
- Pylint enables only R0801 `duplicate-code`; Ruff already covers the rest for
  the same sources, and this must not run them twice.
- Hypothesis is not a scanner. Consumers needing property tests run them
  through the existing `python_test` entry point and keep its JUnit and
  coverage behaviour.
- Ruff continues through `python_lint` and `python_format_check`. Root
  `pyproject.toml` enables B, SIM and PIE via `extend-select` for this
  repository's locked Ruff (editor, Verify/CI Dagger lint). `target-version`
  remains `py311` while `requires-python` is `>=3.14`, so shared fixture and
  consumer trees that still declare earlier minors stay within the linted
  syntax surface; do not treat that as a package runtime floor.

## Verification

`.dagger/src/engineering_ci_module/main.py` declares `fixture_static_analysis`, which
runs every scanner against committed negative and positive sources in
`tests/fixtures/static-app/`. It asserts the pinned version each `uvx` actually
resolved, the native exit code and outcome of each case, that Pyright honours
the consumer's configuration, that unresolved imports raise a stated
limitation, and that Pylint reports R0801 across two files.

Run it explicitly; it is excluded from the default repository checks:

```sh
dagger --env fixtures check --module validation --check=fixture-static-analysis
```

Unit tests for the policy validation, argument construction, exit-code
classification and report shaping run in the normal `tests` check and need no
scanner installed.
