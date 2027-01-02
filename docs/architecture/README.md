# Architecture

This directory defines component responsibilities, interface contracts, execution constraints, and proposed extension boundaries.

- [Repository overview](repository-overview.md) — Project goals, available capabilities, entries, and dependencies; factual basis for the initial AGENTS instructions.

- [Agent instructions](agent-instructions.md) — Scope, authorization, and configuration boundaries for global, project, and specialized instructions.
- [ECI Review Requirements](eci-review-requirements.md) — Direct review contract: authority classification, independent judgment and discovery, four perspectives, 32 rule families, and structured output; experimental validation and actual integration boundaries. Use [stage navigation](eci-review-requirements.md#stage-navigation) for the applicable local execution contract.

- [CLI boundaries](cli-boundaries.md) — User entries, internal Actions calls, and module responsibilities.
- [Local checks](local-checks.md) — Native Dagger Checks, failure propagation, and single-execution reports.
- [CI check applicability](ci-applicability.md) — #167 P0b cumulative changes → existing Check obligations, fail-closed skipping, and report boundaries.
- [Dependency security](dependency-security.md) — Lockfile integrity, security scanning, and quality gates.
- [Change impact selection](selection.md) — Git objects, Tach closure, Selection Plan, and native unittest execution handoff.
- [Expected Checks](expected-checks.md) — Scheduler-independent Plan Expected projection, completeness state, and #66-C boundary.
- [Expected → Result reconciliation](reconciliation.md) — #66-C independent Binding/Reconciliation Receipt, Job routing, and native Result reconciliation.
- [Evidence admission](evidence-admission.md) — #63 T1-a per-instance origin/native facts, Accepted Coverage, and Mixed Gate v2 projection (`project_coverage`, `project_mixed_gate_admission`).
- [Local → Actions handoff](local-actions-handoff.md) — #63 T1-b unwired contract utility (Local → Actions production handoff stopped per #187; local and Actions execute independently).
- [Historical reuse admission](historical-reuse.md) — #63 T2 Actions-only pre-execution equivalence (`admission_equivalence`), historical coverage resolution, adjudication conflict handling, and pre-dispatch DATA/ruleset consumption.
- [Required Assessment](required-assessment.md) — #61 R1 complete stage-specific Required decision, four independent fact classes, Mixed Gate v2 verification (`verify_mixed_gate_projection`, `build_obligation_associations`), and non-Check evidence consumption.
- [Required Assessment Check](required-assessment-check.md) — #61 R2 Assessment → stable GitHub Check Run publication contract.
- [Required Assessment Publish](required-assessment-publish.md) — #61 G2 trusted Actions/Workflow `publish_authority` contract.
- [Required Assessment Protection](required-assessment-protection.md) — #61 G3/R3 read-only Ruleset/Branch Protection observation contract.
- [Required Assessment → Release reconciliation](required-assessment-release.md) — #61 R4 Assessment → Manifest v1/policy snapshot publication reconciliation contract.
- [Required Assessment post-completion stage](required-assessment-post.md) — #61 R5 independent post-completion Assessment (trigger, due window, disposition).
- [Check identity and native results](check-contract.md) — Stable check_id, rule/Profile references, and Native Result/execution-report binding.
- [Terminal Expected binding](terminal-expected.md) — #52-D4 authorized weaver_terminal Expected → post_completion Plan consumption closure contract.
- [Repository Hygiene](hygiene.md) — Native whitespace/forwarding/docs/Vulture/Tach checks and result semantics.
- [Source-set reconciliation](sources.md) — Manifest projection, set differences, conflicts, size/SHA-256, and host Git attributes.
- [Security policy snapshots](security-policy.md) — Trusted policy publication/receipt, anti-rollback, and Runtime decision contract.
- [Release](release/README.md) — Release Workflow gates, evidence, and exception recovery.
- [Testing](testing/README.md) — Pytest reports, explicit quality policy, Python compatibility, and static analysis checks.
- [CI/CD telemetry](cicd-telemetry.md) — GitHub Run/Job → Pipeline/Task evidence artifacts, without duplicating Dagger Function instrumentation.
- [Technology inventory](technology.md) — Adopted, experimental, planned, and removed technologies and [integration records](integrations/README.md).

Parent: [Project documentation](../README.md).
