# Verification Records

This directory retains results of executed verification, risk reviews, and performance measurement evidence.

- [Structured review experiment](review-experiment/README.md) — Explicit consumption validation and historical 2.0 trials and candidate 2.1 output validation; not an engineering quality gate.
- [Release risk review](release-risk-review.md) — v0.4.9 release evidence review, verification levels, and remaining risks at that revision.
- [Authorization dependency review](authorization-closure/README.md) — #125 A/B versioned bidirectional dependency graph and source index, C per-edge Coverage/Gap, D independent review; the fixed snapshot is not current production authorization or a whole-repository graph.
- [Unified defect discovery ledger candidate (PR #129)](https://github.com/dymzz/engineering-ci/pull/129) — Original defect IDs, owner Issues, and implementation dispositions; read current state and actual revision from the PR. Unmerged versions are not adopted definitions on main.
- [Current engineering relationship tooling adoption (#162 C)](https://github.com/dymzz/engineering-ci/issues/162) — Incremental adoption of Sphinx/MyST/Needs/CodeLinks/AutoAPI/Test Reports and applicable RDF capabilities; use actual output according to adoption progress. Does not replace the fixed #125 historical graph or #129 defect ledger. See [task continuity](../architecture/agent-instructions.md#task-continuity-and-evidence-reuse) for agent use and maintenance rules.
- [Dagger native configuration migration](dagger-migration.md) — Module loading, generation compatibility, and input stability verification.
- [Security policy snapshots](security-policy.md) — Local verification of trusted policy inputs, receipt/anti-rollback, and decision contracts.
- [Plan dependency inventory](plan-dependencies/README.md) — #86 A instance matrix, version rejection, and Host/Dagger context evidence.
- [Plan native-result sharing](plan-result-sharing/README.md) — #86 B first-slice same-result object, native failure, artifacts, and targeted Enforce verification.
- [PR #176 review evidence](plan-result-sharing/pr-176/README.md) — Selected Dagger launch and Source observations, the F05 implementation fingerprint check, and the executed Selection adoption sample.
- [IP00 joint candidate](ip00/README.md) — #182 actual merged Source, six-path reconciliation, and native local Verify.
- [Dagger inputs and caching](dagger-input-cache/README.md) — #86 D.1 native verification of online link refresh, offline caching, and same-occurrence result reading.
- [Native tool contracts](native-tool-contract/README.md) — #52 multi-tool satisfaction relationships and actual Host `git`+Lychee execution evidence.
- [Change impact selection](selection.md) — Local verification of Git objects, Tach closure, Plan identity, and native unittest.
- [Python package consolidation](python-package.md) — Verification of a single namespace, isolated wheel installation, and Dagger shared-package wiring.
- [Repository Hygiene](hygiene.md) — Local verification of whitespace/forwarding/docs/Vulture/Tach native results and CLI.
- [Source-set reconciliation](sources.md) — Local verification of Manifest projection, set differences/conflicts/digests/attributes, and Dagger invocation.
- [Weaver native checks](weaver.md) — Fixed Registry, OTLP replay, terminal evidence, and Dagger Check/Artifact contracts.
- [CI/CD telemetry](cicd-telemetry.md) — GitHub Run/Job facts → Pipeline/Task artifacts and local negative-case verification.
- [Producer attribute mapping](cicd-telemetry-attribute-mapping/README.md) — Schema 9 derived artifacts for a fixed actual Attempt and strict native positive/negative cases.
- [Dagger native OTel telemetry](dagger-native-telemetry.md) — Fixed Engine OTLP capture, parent graph correlation, and A.1 evidence index.
- [Weaver](weaver.md) — Registry/Live/Terminal native checks and [evidence summary](weaver-evidence/README.md).
- [Performance measurements](performance/README.md) — CI performance measurement, native caching changes, and sampled data.

Parent: [Project documentation](../README.md).
