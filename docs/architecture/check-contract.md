# Check identity and Native Result contract

Status: #52 Check/Native Result contract, first delivered by
[ECI #52-A](https://github.com/dymzz/engineering-ci/issues/52) (PR #93) and
extended by the Native Tool slice. Contract/result schema version 2;
implemented contract, not a Hook or Required/trusted delivery. Two versions are
independent:

- **Result data schema** (2) formats one Native Result; schema 1 results stay
  readable under their original rules.
- **Check definition version** describes when a Check can be satisfied. Checks
  that gained tool requirements are version 2; version 1 (pre-tool) definitions
  stay readable but cannot satisfy the upgraded Check.

The contract gives one stable `check_id` to a logical Check and a separate,
per-run `result_id`. One Check may require several native tools, each recorded
as its own Native Result. It does not grant Required/Optional or `trusted`
status and does not replace Runtime `tool_id`/`group_id`/`access_id`.

## Existing path inventory

| Path | Current role | Contract status |
| --- | --- | --- |
| `selection._check_scope()` | Emits local display names (`docs`, `tach`, `source`, ...) and applicability | Display name is **not** a Check ID; mapped through the frozen table below |
| `plan_contract.PLAN_VERSION = 2` | Selection/Plan dependency declarations | Unchanged |
| `execution.SCHEMA_VERSION = 1` | Execution Report (`engineering-ci-execution-report`) | Extended with `check_contract`, per-check `check_id`/`result_id`/`native_result`; old fields retained |
| `execution.execute()` | Host execution and native check report | Emits the contract for known built-in checks |
| Dagger `plan-execution` / `execute-plan` | One saved native Plan result | Test/Weaver Container observations emit `dagger` Native Results. Exported Host checks keep `host` origin, `execution:dagger_export` runner and parent Dagger context. The result records Directory/export facts and original Host Report separately |
| Actions reusable selection job | Calls `select` then `execute` | Consumes the host report; no separate contract translation |
| Runtime `tool_id`/`group_id`/`access_id` | Tool/group/access identity | A declared alternative may name a verified `tool_id`; results record only observed evidence. Never inferred from a name and never used as `check_id` |

## Native Producer observations and handoff

`native_producer.py` maps retained observations to the existing schema-2
Native Result contract; it never invokes a tool or grants approval. The Dagger
adapter is `native_results.py`. Both reuse the existing CheckDefinitions and
satisfaction evaluator, without another registry, Result Store or Source
attestation format.

- Plan pytest/unittest use the existing single test execution. The `tests`
  field keeps its original verdict/exit and gains the framework Native Result.
  `checks` exposes that same Result to per-Check consumers; registering or
  selecting the matching framework definition does not start another runner.
  Host and selected Dagger pytest retain argv, the outer exit, and the common
  launcher's record. A refusal records a tool startup failure. A readiness
  record attests the loaded interpreter and pytest distribution. A completed
  record with a matching process exit establishes the native pytest exit,
  including usage exit 4. Missing, unreadable, and incomplete records leave
  the native outcome unknown. Dagger exports `launch.json` and
  `outer-exit-code.txt` when available. JUnit and other report delivery have
  their own diagnostics and preserve any confirmed native outcome.
- Both Plan execution paths pass the validated Plan's Git identity into the
  framework/Weaver adapters before Native Result construction. The Source
  snapshot, declared execution Tree, Head and Index identities are retained
  independently from proof strength: a declaration alone remains
  `identity_only` (or `unknown` without an identity), with no invented content
  digest, verified scope or `byte_tree` claim. Standalone calls without a Plan
  keep their earlier unbound Source description.
- Data consumers use the existing verified `generated_input_refs()` closure
  projection before constructing Native Results. Producer ref, output kind,
  path and measured digest enter each consumer's immutable `input_refs` and
  existing Result identity, alongside native stage predecessor references.
  The outer `generated_input_refs` field mirrors these facts for inspection;
  it is not their only record. An invalid/missing data closure prevents the
  affected consumer from starting and creates no proved input or native exit.
- Plan tests record the actual materialization before execution. With a Data
  Overlay, the delivered view is verified against the pre-overlay Source and
  measured producer outputs. A `source_members` scope pairs the verified
  paths and their `content_digest` with the consumed `materialization_ref`.
  Test imports, installed dependencies, and plugins can add runtime inputs
  beyond those members. Strict Expected matching and Admission reuse require
  a Check input closure. Data Overlay producer refs remain individual native
  inputs. For a Hook profile that requires a strict Expected test witness,
  the Receipt retains the observed native verdict and leaves qualification
  unresolved until the Check input closure is proven.
- Weaver Registry/Live/Terminal map only command records that actually have
  an integer native exit. Each declared stage receives its actual access,
  verified ECI-pinned asset, rule/config digest, original stdio artifact refs
  and predecessor Result IDs. Unstarted later stages are absent. A setup or
  configuration refusal does not invent an exit from the gate. Native exit
  zero followed by a failing semantic/terminal gate stays native zero; the
  failed Check/gate remains separate. Weaver `report.json` and its original
  logs/packages are unchanged; `check-result.json` adds the contract view.
  `weaver-report` reads that view and strict Enforce checks both the original
  gate and the native composition. `sample` remains its earlier diagnostic
  interface, outside these three CheckDefinitions.
- `verification_implementation` uses the existing #63 three-field identity
  (`implementation_id/version/sha256`). `implementation_sources` hashes the
  actual adapter/validator/runtime sources; the identity is also bound into
  Native Result evidence. Changing those bytes changes the implementation
  and Result identities. This is an observation, **not** proof of Runtime
  registration or an approved implementation. #63 independently verifies
  provenance and approval; no approval is inferred from successful execution.
- `execution_identity` identifies the local observation and its parent.
  `plan-execution` accepts paired optional `run-ref` / `attempt-ref`; these
  caller references remain `unverified` (or `not_supplied`). They are not
  authenticated Job Receipts, native Dagger Trace/Origin evidence or a cache
  freshness claim. #87 retains actual Origin attribution.
- Native observations retain the exact input and original output Directory
  IDs/digests. Export handoff records that input Directory, the actual exported
  content ID, before/after Host content IDs and parent execution reference.
  The policy-only Host adapter also retains its original `host/report.json`,
  its byte SHA-256 and actual Result IDs. Dependency consumers preserve their
  existing generated-input/closure and per-Result Source facts. A Host write
  keeps the existing whole-Source refusal and does not relabel prior results.

These associations do not prove a complete tool input closure. Rule, Registry,
Capture and other digests already measured by the native Weaver runtime stay
in `input_refs`; Container Source references conservatively retain unknown or
identity-only binding. #66-P0 owns stronger Source/closure production. The Host
adapter's existing per-Check Source proofs remain at their proven scope.
`source_binding_verified=unknown`, `trusted=false` and
`origin_execution_attributed=false` retain their separate meanings. Terminal
Expected → post_completion Plan binding is the #52-D4 contract slice
(`terminal-expected.md`); #66-B2 remains the authorized Expected producer.
This Producer mapping does not construct Expected obligations or change #63
Admission / #61 Required policy.

## Stable identities

Frozen built-in mapping (not a runtime registry; unknown names are refused, not
reinterpreted):

| Display name | `check_id` |
| --- | --- |
| `whitespace` | `eci/hygiene/whitespace` |
| `forwarding` | `eci/hygiene/forwarding` |
| `docs` | `eci/hygiene/docs` |
| `vulture` | `eci/hygiene/vulture` |
| `tach` | `eci/hygiene/tach` |
| `tach_external` | `eci/hygiene/tach-external` |
| `source` | `eci/sources/reconcile` |
| `unittest` | `eci/tests/unittest` |
| `pytest` | `eci/tests/pytest` |
| `weaver_registry` | `eci/weaver/registry` |
| `weaver_live` | `eci/weaver/live` |
| `weaver_terminal` | `eci/weaver/terminal` |

- `check_id` is stable across Hook Job, Host, Dagger and Actions.
- `unittest` (`eci/tests/unittest`) and `pytest` (`eci/tests/pytest`) are
  intentionally modeled as **distinct Check identities**, not interchangeable
  alternatives under one logical Check ID: the two runners differ in target
  discovery, marker/fixture evaluation, exit codes, and native artifact support
  (JUnit XML on `pytest` only). Cross-framework substitution belongs to an
  explicit Consumer Profile policy rule in `#66`/`#61`.
- `definition_version` and `rule_ref` describe the Check definition/rule
  version; a different rule version is a different result identity. Constructor
  and validator both reject unsupported built-in definition versions.
- `requires_baseline` is controlled per built-in Check: `whitespace` and
  `forwarding` actually read the old source. Their native verdicts require
  resolved `base_commit` in `baseline_ref`; a caller cannot omit it to
  make different comparisons match.
- `requires_post_completion` is controlled per built-in Check and is `True` for
  `weaver_terminal` (`eci/weaver/terminal`):
  - `passed`, `failed`, and `advisory` results for `weaver_terminal` are only
    valid when `phase == "post_completion"` (`POST_COMPLETION_PHASE`), tying
    the Check definition contract to `selection.post_completion_plan()`.
  - Ordinary PR results recording `status="not_applicable"` without
    `post_completion` remain structurally valid as observations, but can never
    match or satisfy a `post_completion` Expected instance.
  - `validate_expected_instance()` rejects a `weaver_terminal` Expected whose
    `phase` is not `"post_completion"`.
- `result_instance` distinguishes runs; `content_id` is the hash of canonical
  result content without the instance, and `result_id` binds both content and
  instance. Validation recomputes both.
- `declared_target_tree` records the plan's intended Tree; it is **not** proof
  that a tool read those bytes. `actual_execution_source`, `verified_input_scope`
  and `binding_status` record the execution level separately.
- `byte_tree` is accepted only when a materializer supplies both a declared
  target Tree and a verified input scope; a Tree field alone yields
  `identity_only`, and a missing scope yields `unknown`.
- `tool_id`/`access_id` are optional definition fields and are never inferred
  from a tool or Job name; per-Check tool requirements are declared separately
  below.
- `definition_version` describes the Check's satisfaction contract. The five
  pre-existing tool-bound hygiene Checks (`docs`, `tach`, `tach_external`,
  `vulture`, `whitespace`) are version 2 while keeping version 1 readable as
  the pre-tool contract; newly registered tool-bound Checks (`unittest`,
  `pytest`, `weaver_registry`, `weaver_live`, `weaver_terminal`) start at
  version 1 with their declared tool requirements. Forwarding is version 2
  because its applicability and AST semantics were restored; its version 1
  results remain readable but do not satisfy version 2. Actionlint and inline
  ShellCheck use version 2 for their structured-output verdict; their version 1
  results also remain readable but cannot satisfy version 2. This is independent
  of the Result data schema.
- A missing identity is `check_identity_missing`; a genuinely executed Check
  retains its original native status and diagnostics. The Host records
  `check_contract=identity_missing` and blocks the top-level Report as
  `blocked/check_contract_invalid`, rather than forging `not_executed`.
- `validate_result()` rejects mutated content, a mismatched `content_id` or
  `result_id`, unknown Check IDs, invalid source binding, invalid execution
  phases, and status/exit contradictions (`passed` with nonzero exit, `failed`
  with zero exit); `validate_definition()` enforces the registered
  `requires_baseline`, `requires_post_completion`, and `tool_requirements`
  properties for known built-ins instead of accepting weakened definitions.
- `not_executed` never carries a native process exit. `not_applicable` may
  report no exit, or a successful process exit with diagnostic evidence; it
  cannot hide a nonzero native failure. `unknown` is never accepted as PASS.
- Execution kinds are explicit: process Checks (`docs`, `tach`, `tach_external`,
  `vulture`, `whitespace`, `unittest`, `pytest`, `weaver_registry`,
  `weaver_live`, `weaver_terminal`) require a real native exit and evidence for
  `passed`, `failed`, and `advisory`; internal Checks (`forwarding`, `source`)
  forbid any non-None `native_exit_code` (`result_internal_exit_forbidden`) and
  require structured evidence for `passed`, `failed`, and `advisory`. Every
  registered Check must declare exactly
  one of these kinds; a Check in neither table, or in both, is refused with
  `check_execution_kind_unknown` / `check_execution_kind_ambiguous` at
  registration, definition validation and Native Result construction/acceptance
  instead of falling back to `unknown`. The kind belongs to the Check (not a
  definition version), so historical definition versions keep it and stored
  Results are not rewritten. Configuration failures are `not_started`,
  carry no Native Result, and cannot be reported as native failures.
- Native `advisory` vs policy `advisory_checks`: `advisory` on a Native Result is
  an **executed native verdict** (process Checks record actual
  `native_exit_code` and `evidence`, e.g. `vulture` `advisory_exit_codes = [3]`;
  internal Checks forbid `native_exit_code` and require `evidence`), distinct from
  Expected/Profile policy `advisory_checks`. Native `advisory` does not satisfy
  strict `satisfy_expected_instance()` (`result_not_passed` -> `insufficient`).
  `#59` Trivy (`engineering_ci.trivy`) reports native gate statuses only and does
  not emit `advisory`.
- `baseline_ref` is part of the result digest when a comparison baseline exists;
  equal new Trees with different baselines produce different `content_id`s.

## Native tool requirements and observed evidence

A built-in Check may declare controlled `ToolRequirement` groups; a Check with
no requirements is an internal ECI analysis and carries no tool evidence:

| `check_id` | Requirement (`after`) | Declared entry | Purpose |
| --- | --- | --- | --- |
| `eci/hygiene/docs` | `inventory` | `git/ls-files` | tracked-file inventory fed to the scan |
| | `links` (`inventory`) | `lychee/docs` | link scan of that document set |
| `eci/hygiene/tach` | `module-graph` | `tach/check` | module-boundary check |
| `eci/hygiene/tach-external` | `external-modules` | `tach/check-external` | external-module check |
| `eci/hygiene/vulture` | `dead-code` | `vulture/dead-code` | dead-code scan |
| `eci/hygiene/whitespace` | `diff-hygiene` | `git/diff-check` | old→new whitespace check |
| `eci/tests/unittest` | `test-runner` | `python/unittest` | standard-library `unittest` runner |
| `eci/tests/pytest` | `test-runner` | `python/pytest` | `pytest` runner (supports JUnit XML) |
| `eci/weaver/registry` | `registry-check` | `weaver/registry-check` | SemConv Registry validation (`weaver_tool`) |
| | `registry-package` (`registry-check`) | `weaver/registry-package` | resolved Registry package build (`weaver_tool`) |
| | `registry-local-check` (`registry-package`) | `weaver/registry-local-check` | packaged Registry verification (`weaver_tool`) |
| | `baseline-check` (`when=registry_baseline_rule`) | `weaver/baseline-check` | baseline SemConv Registry validation (`weaver_tool`) |
| | `baseline-package` (`baseline-check`, `when=registry_baseline_rule`) | `weaver/baseline-package` | baseline Registry package build (`weaver_tool`) |
| | `baseline-local-check` (`baseline-package`, `when=registry_baseline_rule`) | `weaver/baseline-local-check` | baseline packaged Registry verification (`weaver_tool`) |
| | `registry-diff` (`registry-local-check`, `baseline-local-check`, `when=registry_baseline_rule`) | `weaver/registry-diff` | Registry diff against configured baseline (`weaver_tool`) |
| `eci/weaver/live` | `registry-check` | `weaver/registry-check` | SemConv Registry validation (`weaver_tool`) |
| | `registry-package` (`registry-check`) | `weaver/registry-package` | resolved Registry package build (`weaver_tool`) |
| | `registry-local-check` (`registry-package`) | `weaver/registry-local-check` | packaged Registry verification (`weaver_tool`) |
| | `live-check` (`registry-local-check`) | `weaver/live-check` | OTLP live/replay schema check (`weaver_tool`) |
| `eci/weaver/terminal` | `registry-check` | `weaver/registry-check` | SemConv Registry validation (`weaver_tool`) |
| | `registry-package` (`registry-check`) | `weaver/registry-package` | resolved Registry package build (`weaver_tool`) |
| | `registry-local-check` (`registry-package`) | `weaver/registry-local-check` | packaged Registry verification (`weaver_tool`) |
| | `terminal-live-check` (`registry-local-check`) | `weaver/terminal-live-check` | `post_completion` Run/Root terminal check (`weaver_tool`) |
| `eci/hygiene/forwarding`, `eci/sources/reconcile` | none | — | internal analysis |

- Every active requirement must be satisfied: `all-required` across active
  groups, `allowed-alternative` within one group's `alternatives`. Conditional
  requirements declaring `when="registry_baseline_rule"` require a digest-pinned
  controlled `rule_ref` to state `baseline_required=True` or
  `baseline_required=False` explicitly: `True` activates the conditional stages,
  `False` limits evaluation to the three main Registry stages (rejecting
  unexpected baseline/diff results), and omitting `baseline_required` leaves the
  condition unresolved rather than silently defaulting to `False`.
- `after` is a real prerequisite. The satisfying result must reference the
  prerequisite `result_id` in `input_refs` (`kind=check_result`); mere presence
  is not evidence that the tool consumed it.
- A `ToolIdentity` records two independent facts: the invocation entry
  (`access_id` + `authority`) and the ToolAsset identity (`tool_id` +
  `tool_id_source`, optionally `version`/`artifact_sha256`).
  - `eci_local_entry` follows ECI's slash naming (`git/ls-files`); it is not a
    registered Runtime ToolAccess. A verified asset identity may still be
    recorded here (for example an ECI-pinned Lychee binary).
  - `runtime_tool_access` names a registered Runtime #27 ToolAccess in Runtime's
    own text (`trivy.scan`, `trivy.sbom`, ...), not ECI naming, and requires its
    ToolAsset `tool_id` with `tool_id_source="runtime_tool_asset"`.
  - A `tool_id` without a known `tool_id_source` (`runtime_tool_asset` or
    `eci_pinned_asset`) is self-reported and refused; format-only validation
    does not prove a Runtime registration.
  - A local name is never promoted to a Runtime identity by an executable, Hook
    Job or display name. An undeclared version/artifact may be recorded as
    observed evidence (for example a pinned Dagger tool).
- The current definitions are version 2 for the five legacy tool-bound hygiene
  Checks (`docs`, `tach`, `tach_external`, `vulture`, `whitespace`), as well as
  `forwarding`, `actionlint` and `workflow_shellcheck`. The `source` and
  test/Weaver Checks (`unittest`, `pytest`, `weaver_registry`, `weaver_live`,
  `weaver_terminal`) use version 1.
  Weaver requirements pin `tool_id="weaver"`,
  `tool_id_source="eci_pinned_asset"`, version and Linux asset SHA-256 directly
  from `weaver_tool.py`. Version 1 definitions of the five legacy hygiene Checks
  keep their pre-tool rules and stay readable; a version 1 result cannot
  satisfy a version 2 Check (`satisfaction_definition_version_mismatch`).
  Result schema 2 is independent of this definition version.
- Definition validation refuses unknown Check ids/versions, duplicate/unknown
  requirement ids, self references, cycles, empty or duplicate alternatives and
  invalid identities. A definition whose requirements differ from the
  registered definition cannot construct or validate a result.
- Alternative declarations are contract capability, not a production claim: no
  built-in Check currently declares more than one alternative.

A Native Result records the entry that actually ran in `tool`
(`authority`, `access_id`, optional `tool_id`/`tool_id_source`/`version`/
`artifact_sha256`, and `executable`). The record participates in
`content_id`/`result_id`, and the observed entry and asset facts must equal the
declared ones. A tool-bound Check may omit the observation (the native fact is
preserved), but then it cannot satisfy the Check; a tool-less Check must not
claim one. `direct_tool` results additionally require
`authority=runtime_tool_access` with a matching verified `tool_id`, so no
built-in Check currently accepts them.

`evaluate_check_satisfaction(definition, results, *, expected=None)` combines
the Native Results of one Check:

- `satisfied` only when every requirement has a native PASS result matching a
  declared alternative and every `after` edge is evidenced (and when `expected`
  is supplied, resolved `input_refs`, terminal/per-requirement `coverage`, and
  identity constraints hold on that **same** chosen witness tuple);
- otherwise `unsatisfied` with top-level `native_result_missing` when the
  candidate `results` set itself is empty, or per-requirement `result_missing`,
  `result_not_passed`, `prerequisite_unmet`, `prerequisite_unevidenced`, or
  Expected witness failures (`expected_inputs_uncovered`,
  `expected_coverage_unproven`) while keeping each requirement's
  `requirements[].reason` (`result_missing` when that requirement has no
  matching result);
- all supplied results must describe one composable Check instance: equal
  check ID, definition version, rule/profile/Source/baseline; a mixed bag is
  refused with `CheckContractError` (`satisfaction_check_mismatch`,
  `satisfaction_definition_version_mismatch`, `satisfaction_instance_mismatch`).
  Different run/retry instances with equal identity facts are allowed for
  deterministic `result_id` selection only; `#66-C` binds Run/Attempt/Job
  routing eligibility before supplying candidates, and cross-Run trusted reuse
  remains `#63` work;
- for a tool-less Check (`forwarding`, `source`, or historical `v1`),
  `expected=None` keeps `not_applicable/no_tool_requirements`, while an explicit
  `expected` selects a deterministic passing witness matching Expected
  constraints (supporting retries without forcing `len(results) == 1`);
- `selected_result_ids` holds ONLY the witness IDs that satisfied the complete
  Check (including `expected` when given), remaining strictly `[]` on
  `unsatisfied`; `requirements[].satisfied_by` remains local native tool
  satisfaction and does not prove Expected coverage on its own;
- `expected_failures`, `expected_failures_complete`, and deduplicated
  `failure_reasons` record every tool-valid combination (or tool-less
  attempt) rejected by Expected constraints;
- the decision always carries `consumer_scope=supplied_results_only` (or
  `supplied_expected_only` with `expected`), `required=false`, `trusted=false`.
  It is not an ExpectedSet, Evidence Admission or Required decision.

`evaluate_expected_satisfaction(results, expected)` and
`results_cover_expected(results, expected)` evaluate one resolved Expected
Check instance against a coherent candidate set:

- coherent results whose own check/definition/source/rule/baseline differs from
  the target `expected` return `status="unsatisfied"` with
  `reason="native_result_mismatched"` (whereas a heterogeneous mix inside
  `results` raises `CheckContractError`);
- tool-bound Checks (single- and multi-requirement) share
  `evaluate_check_satisfaction(..., expected=expected)`, including
  `coverage_by_requirement` and terminal requirement `coverage` checks;
- `result_covers_expected(result, expected)` shares those same single-tool,
  multi-tool, and tool-less semantics for one result without recursion.

## Public API

`src/engineering_ci/check_contract.py`:

```python
CONTRACT_VERSION = 2
SUPPORTED_RESULT_VERSIONS = frozenset({1, 2})
CHECK_CONTRACT_KIND = "engineering-ci-check-contract"
RESULT_KIND = "engineering-ci-native-check-result"
SATISFACTION_KIND = "engineering-ci-check-satisfaction"
EXECUTION_PHASE = "execution"
POST_COMPLETION_PHASE = "post_completion"
EXECUTION_PHASES = frozenset({EXECUTION_PHASE, POST_COMPLETION_PHASE})

ToolIdentity(access_id, tool_id=None, tool_id_source=None, version=None,
             artifact_sha256=None, authority="eci_local_entry")
ToolRequirement(requirement_id, alternatives, after=())
TOOL_AUTHORITIES = frozenset({"eci_local_entry", "runtime_tool_access"})
TOOL_ASSET_SOURCES = frozenset({"runtime_tool_asset", "eci_pinned_asset"})

definition_for(name) -> CheckDefinition | None   # current definition version
check_id_for(name) -> str | None
validate_definition(definition) -> CheckDefinition  # registered version + requirements
rule_ref(name, version, *, path=None, digest=None) -> dict
profile_ref(name, version) -> dict
source_ref(snapshot, *, declared_target_tree=None, actual_execution_source=None,
           head_commit=None, index_tree=None, content_digest=None,
           verified_scope=(), binding_status=None,
           scope_kind="changed_paths", materialization_ref=None) -> dict
tool_ref(access_id, *, tool_id=None, tool_id_source=None, version=None,
         artifact_sha256=None, authority="eci_local_entry",
         executable=None) -> dict  # observed evidence
native_result(definition, *, source, status, result_origin, result_instance,
              ..., tool=None, phase=None) -> dict
validate_result(result) -> dict
validate_result_set(results) -> bool
evaluate_check_satisfaction(definition, results, *, expected=None) -> dict  # one Check (+ optional Expected)
evaluate_expected_satisfaction(results, expected) -> dict  # coherent candidates vs one resolved Expected
resolve_definitions(required=None) -> dict   # requested_names only
result_matches_expected(result, expected) -> bool  # candidate identity only
validate_expected_instance(expected) -> dict  # one supplied scoped Check, no completeness
result_covers_expected(result, expected) -> bool  # one result; unified requirement/Expected check
results_cover_expected(results, expected) -> bool  # boolean wrapper over evaluate_expected_satisfaction
```

Result origins: `host`, `dagger`, `actions`, `direct_tool`, `unknown` (there is
intentionally no separate `container` Origin; container executions inside Dagger
use `dagger`, while exported Host executions keep `host`). Result statuses:
`passed`, `failed`, `advisory`, `not_applicable`, `not_executed`, `unknown`.

## Representative result

Illustrative payload (hashes/Tree values shown as placeholders, not a
copy-pastable validated Result):

```json
{
  "kind": "engineering-ci-native-check-result",
  "schema_version": 2,
  "check": {
    "check_id": "eci/hygiene/docs",
    "definition_version": 2,
    "tool_id": null,
    "access_id": null,
    "rule_ref": {
      "name": "engineering-ci.hygiene",
      "version": "1",
      "path": "ci-hygiene.toml",
      "sha256": "…"
    },
    "profile_ref": null
  },
  "source_ref": {
    "snapshot": "worktree",
    "declared_target_tree": "...",
    "actual_execution_source": "worktree",
    "head_commit": "...",
    "verified_input_scope": ["docs/guide.md"],
    "scope_kind": "changed_paths",
    "binding_status": "content_digest",
    "content_digest": "..."
  },
  "input_refs": [
    {"kind": "check_result", "result_id": "sha256:…", "path": "git/ls-files"},
    {"kind": "config", "path": "ci-hygiene.toml", "sha256": "…"}
  ],
  "status": "passed",
  "native_exit_code": 0,
  "result_origin": "host",
  "tool": {
    "access_id": "lychee/docs",
    "tool_id": null,
    "tool_id_source": null,
    "version": null,
    "artifact_sha256": null,
    "authority": "eci_local_entry",
    "executable": "lychee"
  },
  "runner_ref": "execution:host",
  "result_instance": "run-id:host:0:docs:lychee/docs",
  "artifact_refs": [],
  "coverage": null,
  "evidence": {"stdout": "", "stderr": "", "findings": []},
  "baseline_ref": null,
  "reason": null,
  "content_id": "sha256:…",
  "result_id": "sha256:…"
}
```

This is the `links` result of the real `docs` execution; the separate
`git/ls-files` result is referenced by `input_refs` and recorded under the
Check's `native_results`. `binding_status` is explicit: `byte_tree` (a
materializer verified the exact Tree and full input closure), `content_digest`
(a content digest over the listed scope), `identity_only` (commit/index/Tree
identity without byte verification), or `unknown`. `byte_tree` requires
`scope_kind="full_input_closure"` and a `materialization_ref`. The
`source_members` scope requires `content_digest` and a `materialization_ref`
for the consumed directory.

## Definition scope

`resolve_definitions(required)` resolves an **explicit request list** only; it
never claims the consumer-wide set:

- all requested known → `complete`, reason `requested_names_complete`;
- some known, some missing → `partial` with `missing[]`;
- only unknown names → `unknown`;
- empty list or omitted input → `unknown`, reason `empty_request_not_proof` /
  `required_scope_missing`; neither is a legal "0 Expected" proof.

`result_matches_expected` is **candidate identity association only**. It does
not assert native PASS, input-equivalence coverage, an ExpectedSet-complete
scope, Evidence Admission or Required Gate. For comparison-dependent built-in
Checks, a missing or mismatched expected `baseline_ref` does not match.

`validate_expected_instance`, `result_covers_expected`, `results_cover_expected`,
and `evaluate_expected_satisfaction` remain **single-supplied-Check primitives**:
a scoped rule/source/definition/baseline can be structurally checked and an
actual native PASS tuple associated with that instance. They do **not**
establish the completeness or authenticity of the consumer's Expected
collection, input closure provenance, Run/Attempt routing qualification,
Evidence Admission or Required Gate. For a built-in comparison-dependent Check,
the supplied Expected instance must include the real baseline.
When an Expected instance explicitly declares `input_refs`, each declared
input must be represented by an identical Native Result input reference across
the selected witness tuple (for `results_cover_expected` /
`evaluate_expected_satisfaction`, on the selected successful candidates, never
completed by failed or unselected attempts). Additional real inputs are allowed;
a mismatched digest cannot be overlooked. An explicitly declared `coverage`
claim is checked against terminal requirements (or per requirement when
`coverage_by_requirement` is supplied, so an upstream `inventory` cannot stand
in for terminal `lychee/docs` link coverage). For a tool-bound Check, both
`result_covers_expected()` and `evaluate_expected_satisfaction()` route through
`evaluate_check_satisfaction()`; a multi-requirement Check can never be covered
by one result, so callers (`#66-C`) pass the instance's candidate list to
`evaluate_expected_satisfaction(results, expected)` and cite `selected_result_ids`.
These local comparisons do not prove consumer-wide Expected completeness or
trusted source provenance.

**No consumer-wide Expected/Required coverage API is produced by this #52
slice.** The earlier `validate_completeness_receipt` and
`validate_expected_coverage` were withdrawn before release because
structural receipt strings cannot prove a Profile's ExpectedSet is complete,
including a legitimate empty set. Follow the existing
[Profile → Expected Requirements → Plan → Assessment](../../design/execution-graph/provider-and-gates.md)
design: #66-B derives the scoped Expected instances from the effective Profile,
#66-C reconciles routing and Native Results, #63 admits trusted coverage and
#61 makes the Required Gate decision. An empty Required subset does not imply
an empty set of applicable Checks.

## Execution Report integration

`execution.execute()` keeps its existing fields and status (`blocked` remains an
execution-layer refusal). For every selected check it adds:

- `check_id`, `check_version`;
- `check_contract` status (`valid`, `identity_missing`, or a contract error);
- `source_ref`, `result_origin`;
- `result_id` and the full `native_result` (the primary result);
- `native_results` — all Native Results of this Check. A Check whose declared
  chain has several tools (currently `docs`) emits one result per entry, each
  with its own `result_id`; the later result references the prerequisite
  `result_id` in `input_refs`;
- `native_satisfaction` — the local decision from
  `evaluate_check_satisfaction()` over `native_results`.

A Check that reports native `passed` while its declared composition is
`unsatisfied` blocks the Report with
`blocked/native_satisfaction_incomplete`. The same block applies to a
`not_applicable` verdict whose own Native Results contain a failed tool: a
failed `git ls-files` inventory cannot be used as proof that no document is
applicable. A genuinely empty document set with a successful inventory stays
`not_applicable` and does not become a failure.

In the Host `docs` path a failed inventory with no usable target is a
pre-execution failure for the Check verdict (`git_inventory_failed`,
`execution_started=false`), but the inventory tool itself already ran: its
Native Result is kept in `native_results` with the real exit/stderr, while no
Lychee result or exit is fabricated (`check_contract=not_started` refers only
to the link-scan stage). `native_satisfaction` is `unsatisfied`, and the Report
fails. When changed documents remain, Lychee still runs and the native
satisfaction gate blocks the PASS because the inventory requirement failed.

Unknown selected names remain `not_executed` with `check_identity_missing`. The
report top-level adds `check_contract` kind/version. The Host `docs` Check now
passes the document list to Lychee as arguments; real Lychee rejects an
invocation without inputs, so the previous stdin invocation could never produce
a valid native result.

## Verification

`tests/test_check_contract.py` covers the version-1 primitives and migration
compatibility; `tests/test_native_tool_contract.py` covers the Native Tool
extension:

- the real built-in Check tool requirements, entries and definition versions;
- duplicate requirement ids, unknown prerequisites, self references, cycles,
  empty/duplicate alternatives and invalid identities are refused;
- a forged definition with different tool requirements cannot construct a
  result; unknown Check ids/versions are refused by `validate_definition`;
- undeclared tool evidence, tool identity claims without a verified declaration
  and tool evidence on a tool-less Check are refused;
- ECI-local entries may record a verified ToolAsset identity with its source;
  a `tool_id` without a known `tool_id_source` is refused. A
  `runtime_tool_access` identity accepts Runtime's registered key text (for
  example `trivy.scan`) and requires its ToolAsset id with
  `tool_id_source=runtime_tool_asset`; `direct_tool` requires that authority;
- observed tool evidence participates in `content_id`/`result_id`;
- satisfaction requires every declared result, allows a declared alternative,
  and requires an evidenced prerequisite `result_id` reference;
- results from another Check are refused, a tool-less Check is
  `not_applicable`, and the decision never claims Required/trusted;
- `result_covers_expected()` and `evaluate_check_satisfaction()` agree for the
  same single result (bare PASS without the declared tool covers nothing;
  a valid Tool Observation covers; internal tool-less checks keep coverage);
- results of one Check from different rule/profile/Source/baseline instances
  are refused, while equal instances from different run ids are allowed;
- a schema 1 / definition version 1 result stays readable but cannot satisfy
  the version 2 Check, while it still covers its own version 1 expectation;
- one result cannot cover a multi-tool Check.

`tests/test_execution.py` additionally checks that the real `docs` path emits
`git/ls-files` and `lychee/docs` results for one `check_id` (version 2),
references the inventory `result_id` from the Lychee result, records
`satisfied` satisfaction, invokes Lychee with explicit document targets, blocks
a native PASS whose composition is unsatisfied, keeps a genuinely empty document
set `not_applicable` (not failed), and on a failed inventory with no target
keeps the real failed inventory Native Result (exit/stderr), fabricates no
Lychee result, reports `unsatisfied` and does not PASS.

The real Host `git` + Lychee execution (pass and broken-link cases, actual
exits and the resulting Report) is recorded in
[verification/native-tool-contract](../verification/native-tool-contract/README.md).

## Limits / next slices

- **Per-Producer Source closure matrix (`execution.execute()` / `build_source_resolution()` / `build_pre_execution_source_proof()`)**:
  - **Verified (`check_input_closure` on Host `worktree`, `full_input_closure`/`byte_tree` on verified Host `index`/`commit`/`push`/`pr_merge`)**: only Checks whose tool-relevant inputs form a closed static set — `whitespace` (requires resolved Git ODB `base_commit`, `.gitattributes`, and effective Git `core.whitespace` / `git rev-parse --git-path info/attributes` / `core.attributesFile` and all Git-resolved effective attributes of every checked path (`git check-attr -a -z --stdin`, covering default user-level attributes and attributes such as `conflict-marker-size`/`diff` that also change `git diff --check`) captured without mid-execution drift in `environment_inputs` / `evidence.git_whitespace_config`), `forwarding` (requires resolved Git ODB `base_commit`), `--offline` `docs` (with succeeded `inventory` / configured `suffixes` & `excluded_prefixes`), and local `tach` (`tach.external == false` with `tach.toml` on disk). Incoming `data` prerequisite edges require verified producer results and `verify_artifact_output` SHA-256 closure (`evaluate_edge` / `generated_input_refs`), never bare `artifact_paths`, and evaluate `build_pre_execution_source_proof()` against a `build_consumer_view()` overlay matching `execution.execute()`. `build_pre_execution_source_proof()` downgrades pre-execution snapshots from `byte_tree` to `content_digest`, marks `actual_execution_source="planned_host_worktree"` with `execution_started=false`/`trusted=false`/`required=false`, binds `rule_ref`, `profile_ref`, `baseline_ref`+`baseline_source_ref` (Git ODB verified), `environment_inputs`, active `tool_identities`, `prerequisite_inputs`, and `closure_digest` (supporting multi-ref `per_ref` scoping). `compare_pre_execution_to_historical_result()` evaluates **only single-Result factual input equivalence** (`comparison_scope="single_native_result"`, `whole_check_reuse_admitted=false`, `check_satisfaction_evaluated=false`, `trusted=false`, `admission_status="not_evaluated"`); composite all-required/after/alternative satisfaction remains owned by `check_contract.evaluate_expected_satisfaction()` and future `#63 T2` admission.
  - **Limited**: Test runners record verified `source_members` on a bound materialization, including verified Data Overlays. `vulture` (open-world dead-code scan), `tach_external` (external module inspection), online `docs`, limited `source` checks, and executions without verified member bytes retain their applicable `changed_paths` or identity scope. Closed input equivalence for these invocations remains unverified.
  - **Downstream obligations**: `#63` issuer/admission trust, `#61` Required Gate, and `#72/#102` Hook dispatch and collection each apply their own contracts.
- No verified Runtime ToolAsset identity exists for the Host `git`/Lychee/
  Vulture/Tach tools, so their results keep `authority=eci_local_entry`,
  `tool_id=null` and `tool_id_source=null`. The `runtime_tool_access` authority
  and `tool_id_source` mark where a registered Runtime #27 ToolAccess/ToolAsset
  may be used; this contract does not verify that registration, and no adapter
  supplies one yet.
- Definition version 1 remains the pre-tool contract for the five tool-bound
  Checks. Consumers must select the version they intend: a version 1 result or
  expectation never satisfies a version 2 Check. No second version catalogue is
  created; the controlled table lives in `check_contract`.
- Dagger `execute-plan` forwards verified `profile_ref` only when `Plan`
  carries a verified `EffectiveProfile` (`expected_checks`, `inputs.effective_profile`,
  `generator.effective_profile_sha256`), the directory matches its declared
  content version, and `repo_target_tree` config matches disk. A version 1
  directory identity also requires matching version 2 evidence from the
  native Git Tree.
  Dagger-exported Host results use `identity_only` or narrowed Source scopes.
  Dagger `tach-check` and `lychee-check` use their existing JSON formats.
- For a Dagger-exported `index`, `whitespace` can prove its own Source closure.
  Native Git compares the captured baseline tree and Index tree using the target
  tree's attributes, a fresh Git configuration and the exported object store.
  The Result records the exact paths and Git settings observed before and after
  the comparison. Independent reconciliation reconstructs the same input
  reference from the captured Index and requires it on the native Result.
- The `all-required` relation is real only for `docs` (`git` + Lychee). No
  production `allowed-alternative` instance exists yet; the alternative path is
  covered by controlled contract tests, and `after` edges are declared only
  where a real consumption is wired.
- Only the frozen built-in checks have IDs (`CHECK_IDS`). Registering
  `unittest`, `pytest`, `weaver_registry`, `weaver_live`, and `weaver_terminal`
  definitions makes them resolvable via `definition_for()` /
  `resolve_definitions()`; wiring actual Native Result producers in
  `execution.execute()`, `selection.run_tests()`, and Weaver Dagger/Host
  outputs, plus `dagger_export` -> `host` Source Handoff, are covered by D2/D3.
  Post-completion Check Expected binding is the #52-D4 contract slice
  (`terminal-expected.md`); production execute-plan injection and #63/#61
  remain subsequent work. External native tools and Runtime Check/Profile
  interfaces still require the later contract work.
- `profile_ref` is pass-through metadata; it cannot grant Required/trusted.
- `resolve_definitions` resolves only the built-in scope; Expected Check
  enumeration, Job routing and Required aggregation remain #66/#63/#61 work.
- `result_matches_expected` is candidate identity association, not a
  satisfaction, trusted coverage, applicability or Required decision.
- If a native Check ran but its Result contract is invalid, its original
  native status and diagnostics remain in the Report; `execution.execute()`
  blocks with `check_contract_invalid`. Configuration/pre-tool failures,
  including a missing Tach config, are `not_started` without a Native Result
  and preserve the original failure reason; a prerequisite tool that already ran
  (the `docs` inventory) keeps its real Native Result even when the Check's own
  verdict process never started.

